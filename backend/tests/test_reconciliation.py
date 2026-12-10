import pytest
from sqlalchemy import func, select

from app.constants import PaymentStatus as S
from app.db import session_scope
from app.models import AuditLog, ReconciliationCase, ReconciliationItem, ReconciliationRun, SystemSetting
from app.services import events, locks, orchestrator, payments, reconciliation as rec
from tests.conftest import load, make_payment


def ok_payment(amount=10_000, scenario=None):
    pid = make_payment(amount=amount, scenario=scenario)
    orchestrator.process_payment(pid, force=True)
    return pid


def cases(case_type=None):
    with session_scope() as s:
        q = select(ReconciliationCase)
        if case_type:
            q = q.where(ReconciliationCase.case_type == case_type)
        rows = s.scalars(q).all()
        s.expunge_all()
        return rows


def sim_of(sims, pid):
    return sims[load(pid).provider_id], load(pid).provider_id


def uncertain_payment(sims):
    """Provider captured the money but PayShield could not learn the outcome."""
    pid = make_payment(scenario="TIMEOUT_AFTER_SUCCESS")
    for s in sims.values():
        s.lookup_down = True
    assert orchestrator.process_payment(pid, force=True) == S.REQUIRES_RECONCILIATION
    for s in sims.values():
        s.lookup_down = False
    return pid


def test_clean_statement_matches_everything(sims):
    pids = [ok_payment() for _ in range(3)]
    _, prov = sim_of(sims, pids[0])
    out = rec.run_reconciliation(prov)
    assert out["status"] == "COMPLETED" and out["mismatch_rows"] == 0 and out["cases_opened"] == 0
    assert out["matched_rows"] >= 1 and cases() == []


def test_uncertain_payment_is_auto_resolved_from_provider_evidence(sims):
    pid = uncertain_payment(sims)
    prov = load(pid).provider_id
    out = rec.run_reconciliation(prov)
    assert out["auto_resolved"] == 1
    p = load(pid)
    assert p.status == S.SUCCEEDED and p.provider_reference
    c = cases("STATUS_MISMATCH")[0]
    assert c.status == "AUTO_RESOLVED" and c.evidence["lookup_status"] == "SUCCESS" and c.resolved_by == "reconciliation-engine"
    assert any(h["action"] == "AUTO_RESOLVED" for h in c.history)


def test_policy_can_disable_auto_resolution(sims):
    pid = uncertain_payment(sims)
    with session_scope() as s:
        row = s.get(SystemSetting, "reconciliation.policy")
        row.value = {**row.value, "auto_resolve_pending_to_succeeded": False}
    out = rec.run_reconciliation(load(pid).provider_id)
    assert out["auto_resolved"] == 0 and out["escalated"] >= 1
    assert load(pid).status == S.REQUIRES_RECONCILIATION
    assert cases("STATUS_MISMATCH")[0].status == "ESCALATED"


def test_amount_mismatch_is_escalated_and_never_auto_fixed(sims):
    pid = ok_payment(amount=10_000)
    sim, prov = sim_of(sims, pid)
    sim.tamper(pid, amount_paise=9_000)
    out = rec.run_reconciliation(prov)
    assert out["mismatch_rows"] == 1 and out["auto_resolved"] == 0
    c = cases("AMOUNT_MISMATCH")[0]
    assert c.status == "ESCALATED" and c.provider_snapshot["amount_paise"] == 9_000 and c.internal_snapshot["amount_paise"] == 10_000
    assert load(pid).amount_paise == 10_000                                # the financial record was not touched


def test_provider_says_failed_but_we_say_succeeded_is_escalated(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim.tamper(pid, status="FAILED")
    rec.run_reconciliation(prov)
    assert load(pid).status == S.SUCCEEDED
    assert cases("STATUS_MISMATCH")[0].status == "ESCALATED"


def test_settlement_mismatch(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim.tamper(pid, settled_paise=1)
    rec.run_reconciliation(prov)
    assert cases("SETTLEMENT_MISMATCH")


def test_provider_transaction_unknown_to_payshield(sims):
    ok_payment()
    sims["alpha"].inject({"payment_id": "PAY-GHOST", "amount_paise": 777, "status": "SUCCESS", "provider_reference": "A-GHOST"})
    rec.run_reconciliation("alpha")
    c = cases("MISSING_INTERNAL")[0]
    assert c.payment_id == "PAY-GHOST" and c.status == "ESCALATED"


def test_internal_capture_missing_at_provider(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim._by_payment.pop(pid)
    sim._by_key.clear()
    rec.run_reconciliation(prov)
    assert cases("MISSING_PROVIDER")[0].payment_id == pid


def test_duplicate_provider_capture_is_escalated_as_possible_double_charge(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim.inject({"payment_id": pid, "amount_paise": 10_000, "status": "SUCCESS", "provider_reference": "DUP-1", "idempotency_key": "dup"})
    rec.run_reconciliation(prov)
    c = cases("DUPLICATE_RECORD")[0]
    assert c.status == "ESCALATED" and len(c.provider_snapshot["records"]) == 2


def test_repeated_runs_do_not_multiply_cases(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim.tamper(pid, amount_paise=1)
    rec.run_reconciliation(prov)
    rec.run_reconciliation(prov)
    assert len(cases("AMOUNT_MISMATCH")) == 1
    assert any(h["action"] == "SIGHTED_AGAIN" for h in cases("AMOUNT_MISMATCH")[0].history)


def test_overlapping_runs_are_prevented_by_a_lock(sims):
    pid = ok_payment()
    prov = load(pid).provider_id
    assert locks.acquire(f"reconciliation:{prov}", 60, owner="another-worker")
    assert rec.run_reconciliation(prov)["skipped"] is True
    locks.release(f"reconciliation:{prov}", "another-worker")
    assert rec.run_reconciliation(prov)["status"] == "COMPLETED"


def test_provider_outage_fails_the_run_and_dead_letters(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim.unavailable = True
    out = rec.run_reconciliation(prov)
    assert out["status"] == "FAILED"
    with session_scope() as s:
        from app.models import DeadLetter
        assert s.scalars(select(DeadLetter).where(DeadLetter.source == "RECONCILIATION")).first()


def test_requires_reconciliation_event_opens_case_and_settlement_closes_it(sims):
    pid = uncertain_payment(sims)
    while events.relay_batch()["claimed"]:
        pass
    assert cases("UNCERTAIN_OUTCOME")[0].status == "OPEN"
    from app.services import orchestrator as o
    assert o.resolve_unknown(pid) == S.SUCCEEDED
    while events.relay_batch()["claimed"]:
        pass
    assert cases("UNCERTAIN_OUTCOME")[0].status == "AUTO_RESOLVED"


def test_csv_import_matches_but_never_auto_resolves(sims):
    pid_ok, pid_unc = ok_payment(), uncertain_payment(sims)
    csv_text = f"payment_id,amount_paise,status\n{pid_ok},10000,SUCCESS\n{pid_unc},10000,SUCCESS\nPAY-NOPE,500,FAILED\n"
    with session_scope() as s:
        out = rec.import_csv(s, csv_text, "stmt.csv", actor="op@x")
    assert out["total_rows"] == 3 and out["matched"] == 1 and out["missing"] == 1 and out["mismatched"] == 1
    assert load(pid_unc).status == S.REQUIRES_RECONCILIATION                # a bare file is not independent provider evidence
    assert cases("STATUS_MISMATCH")[0].status == "ESCALATED"


@pytest.mark.parametrize("bad", ["nope\n1,2,3", "payment_id,amount_paise,status\nP,abc,SUCCESS", "payment_id,amount_paise,status\nP,-5,SUCCESS",
                                 "payment_id,amount_paise,status\nP,5,WEIRD"])
def test_csv_import_validation(bad, sims):
    with pytest.raises(ValueError):
        with session_scope() as s:
            rec.import_csv(s, bad, "x.csv", actor="op@x")


def test_manual_resolution_is_audited_and_single_use(sims):
    pid = ok_payment()
    sim, prov = sim_of(sims, pid)
    sim.tamper(pid, amount_paise=1)
    rec.run_reconciliation(prov)
    cid = cases("AMOUNT_MISMATCH")[0].case_id
    with session_scope() as s:
        rec.resolve_case(s, cid, resolution="provider typo, confirmed with bank", actor="op@x")
    with pytest.raises(ValueError):
        with session_scope() as s:
            rec.resolve_case(s, cid, resolution="again", actor="op@x")
    with session_scope() as s:
        assert s.scalars(select(AuditLog).where(AuditLog.action == "RECONCILIATION_CASE_RESOLVED")).first()
