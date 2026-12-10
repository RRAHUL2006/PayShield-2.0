"""HTTP API: auth, RBAC, idempotency, refund approval flow, legacy aliases, error hygiene, rate limiting."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import reset_settings_cache
from app.db import session_scope
from app.models import AuditLog, User
from app.security import hash_password

PW = "Str0ng#Password1"


def _mk_user(email, role, limit=None):
    with session_scope() as s:
        s.add(User(email=email, full_name=role.title(), password_hash=hash_password(PW), role=role, approval_limit_paise=limit))


@pytest.fixture
def client(sims, inline):
    from app.main import create_app
    _mk_user("admin@x.io", "ADMIN")
    _mk_user("op@x.io", "OPERATOR")
    _mk_user("approver@x.io", "APPROVER", 1_000_000)
    _mk_user("small@x.io", "APPROVER", 5_000)
    _mk_user("viewer@x.io", "VIEWER")
    return TestClient(create_app(), raise_server_exceptions=False)


def login(client, email):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def new_payment(client, headers, amount=10_000, key=None, **extra):
    body = {"customer_name": "Asha", "customer_email": "asha@example.com", "amount_paise": amount, "method": "UPI", **extra}
    return client.post("/api/v1/payments", json=body, headers={**headers, "Idempotency-Key": key or uuid.uuid4().hex})


# ───────────────────────── authentication ─────────────────────────
def test_login_and_me(client):
    h = login(client, "op@x.io")
    me = client.get("/api/v1/auth/me", headers=h).json()
    assert me["email"] == "op@x.io" and me["role"] == "OPERATOR"


def test_bad_credentials_look_identical_for_unknown_and_known_users(client):
    a = client.post("/api/v1/auth/login", json={"email": "op@x.io", "password": "wrong-password"})
    b = client.post("/api/v1/auth/login", json={"email": "nobody@x.io", "password": "wrong-password"})
    assert a.status_code == b.status_code == 401 and a.json()["detail"] == b.json()["detail"]
    with session_scope() as s:
        assert len(s.scalars(select(AuditLog).where(AuditLog.action == "LOGIN_FAILED")).all()) == 2


def test_protected_endpoints_require_auth(client):
    for path in ("/api/v1/payments", "/api/v1/analytics/summary", "/api/v1/approvals", "/api/v1/audit-logs"):
        assert client.get(path).status_code == 401
    assert client.get("/api/v1/payments", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_deactivated_user_token_stops_working(client):
    h = login(client, "viewer@x.io")
    with session_scope() as s:
        s.scalars(select(User).where(User.email == "viewer@x.io")).one().is_active = False
    assert client.get("/api/v1/payments", headers=h).status_code == 401


def test_login_is_rate_limited(client, monkeypatch):
    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_MINUTE", "3")
    reset_settings_cache()
    codes = [client.post("/api/v1/auth/login", json={"email": "op@x.io", "password": "nope-nope"}).status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]


def test_api_key_auth_and_one_time_display(client):
    admin = login(client, "admin@x.io")
    r = client.post("/api/v1/auth/api-keys", json={"name": "ci", "role": "VIEWER"}, headers=admin)
    key = r.json()["api_key"]
    assert key.startswith("psk_")
    assert client.get("/api/v1/payments", headers={"X-API-Key": key}).status_code == 200
    assert client.post("/api/v1/payments", json={}, headers={"X-API-Key": key, "Idempotency-Key": "k"}).status_code in (403, 422)
    listed = client.get("/api/v1/auth/api-keys", headers=admin).text
    assert key not in listed
    kid = client.get("/api/v1/auth/api-keys", headers=admin).json()[0]["id"]
    client.delete(f"/api/v1/auth/api-keys/{kid}", headers=admin)
    assert client.get("/api/v1/payments", headers={"X-API-Key": key}).status_code == 401


# ───────────────────────── RBAC ─────────────────────────
@pytest.mark.parametrize("email,expected", [("viewer@x.io", 403), ("approver@x.io", 403), ("op@x.io", 201), ("admin@x.io", 201)])
def test_who_may_create_payments(client, email, expected):
    assert new_payment(client, login(client, email)).status_code == expected


def test_audit_log_access_is_restricted(client):
    assert client.get("/api/v1/audit-logs", headers=login(client, "viewer@x.io")).status_code == 403
    assert client.get("/api/v1/audit-logs", headers=login(client, "op@x.io")).status_code == 200


def test_user_management_is_admin_only(client):
    body = {"email": "new@x.io", "password": PW, "role": "VIEWER"}
    assert client.post("/api/v1/users", json=body, headers=login(client, "op@x.io")).status_code == 403
    assert client.post("/api/v1/users", json=body, headers=login(client, "admin@x.io")).status_code == 201
    assert client.post("/api/v1/users", json=body, headers=login(client, "admin@x.io")).status_code == 409


# ───────────────────────── payments ─────────────────────────
def test_create_and_fetch_payment_end_to_end(client):
    h = login(client, "op@x.io")
    r = new_payment(client, h)
    assert r.status_code == 201 and r.json()["replayed"] is False
    pid = r.json()["payment_id"]
    d = client.get(f"/api/v1/payments/{pid}", headers=h).json()
    assert d["status"] == "SUCCEEDED" and d["provider_reference"] and len(d["attempts"]) == 1 and d["events"]
    assert "request_fingerprint" not in d and "extra" not in d


def test_idempotency_over_http(client):
    h = login(client, "op@x.io")
    a = new_payment(client, h, key="same")
    b = new_payment(client, h, key="same")
    assert b.status_code == 200 and b.json()["replayed"] is True and a.json()["payment_id"] == b.json()["payment_id"]
    assert new_payment(client, h, key="same", amount=999).status_code == 409
    assert client.post("/api/v1/payments", json={"customer_name": "A", "customer_email": "a@b.co", "amount_paise": 5, "method": "UPI"}, headers=h).status_code == 422


@pytest.mark.parametrize("bad", [{"amount_paise": 0}, {"amount_paise": 100_000_001}, {"customer_email": "not-an-email"}, {"method": "Cheque"},
                                 {"currency": "JPY"}, {"customer_name": ""}])
def test_validation_errors_do_not_echo_input(client, bad):
    r = new_payment(client, login(client, "op@x.io"), **bad)
    assert r.status_code == 422 and "request_id" in r.json()
    assert "Cheque" not in r.text and "not-an-email" not in r.text


def test_legacy_api_alias_works(client):
    h = login(client, "op@x.io")
    pid = client.post("/api/payments", json={"customer_name": "A", "customer_email": "a@b.co", "amount_paise": 500, "method": "Card"},
                      headers={**h, "Idempotency-Key": "legacy-1"}).json()["payment_id"]
    assert client.get(f"/api/payments/{pid}", headers=h).status_code == 200
    assert client.get("/api/payments?status=SUCCESS", headers=h).json()          # v1 spelling still filters correctly
    assert client.get("/api/analytics/summary", headers=h).json()["total_transactions"] == 1


def test_list_filter_search_and_csv_export(client):
    h = login(client, "op@x.io")
    new_payment(client, h, customer_name="=cmd|calc")
    new_payment(client, h, amount=777)
    assert len(client.get("/api/v1/payments?search=777", headers=h).json()) == 0         # search is on id/name/email, not amount
    assert len(client.get("/api/v1/payments?limit=1", headers=h).json()) == 1
    csv_text = client.get("/api/v1/payments/export.csv", headers=h).text
    assert "'=cmd|calc" in csv_text and ",=cmd" not in csv_text                            # formula injection neutralised


def test_simulate_contract_and_sandbox_gate(client, monkeypatch, recorder):
    from app import dispatch
    dispatch.set_dispatcher(dispatch.RecordingDispatcher())                               # leave the payment VALIDATED
    h = login(client, "op@x.io")
    pid = new_payment(client, h).json()["payment_id"]
    r = client.post(f"/api/v1/payments/{pid}/simulate", json={"outcome": "FAILED", "failure_code": "BANK_DECLINED"}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "FAILED"
    assert client.post(f"/api/v1/payments/{pid}/simulate", json={"outcome": "SUCCESS"}, headers=h).status_code == 409
    monkeypatch.setenv("SANDBOX_MODE", "false")
    reset_settings_cache()
    assert client.post(f"/api/v1/payments/{pid}/simulate", json={"outcome": "SUCCESS"}, headers=h).status_code == 403
    assert new_payment(client, h, sandbox_scenario="DECLINE_BANK").status_code == 403


def test_manual_retry_over_http(client):
    h = login(client, "op@x.io")
    pid = new_payment(client, h, sandbox_scenario="TIMEOUT_NOT_PROCESSED").json()["payment_id"]
    assert client.get(f"/api/v1/payments/{pid}", headers=h).json()["status"] == "SUCCEEDED"       # safe failover handled it
    assert client.post(f"/api/v1/payments/{pid}/retry", json={}, headers={**h, "Idempotency-Key": "r1"}).status_code == 409   # not FAILED
    bad = new_payment(client, h, sandbox_scenario="DECLINE_BANK").json()["payment_id"]
    assert client.post(f"/api/v1/payments/{bad}/retry", json={}, headers={**h, "Idempotency-Key": "r2"}).status_code == 409   # not retryable


# ───────────────────────── refunds & approvals ─────────────────────────
def _refund(client, h, pid, amount=None, key=None):
    body = {"reason": "dup charge"} | ({"amount_paise": amount} if amount else {})
    return client.post(f"/api/v1/payments/{pid}/refunds", json=body, headers={**h, **({"Idempotency-Key": key} if key else {})})


def test_refund_requires_human_approval_end_to_end(client):
    op, ap = login(client, "op@x.io"), login(client, "approver@x.io")
    pid = new_payment(client, op).json()["payment_id"]
    r = _refund(client, op, pid, 4000)
    assert r.status_code == 202 and r.json()["status"] == "PENDING_APPROVAL"
    assert client.get(f"/api/v1/payments/{pid}", headers=op).json()["refunded_paise"] == 0
    req_id, ref_id = r.json()["approval_request_id"], r.json()["refund_id"]
    assert client.post(f"/api/v1/approvals/{req_id}/approve", headers=op).status_code == 403          # operators cannot approve
    assert client.post(f"/api/v1/approvals/{req_id}/approve", headers=login(client, "viewer@x.io")).status_code == 403
    done = client.post(f"/api/v1/approvals/{req_id}/approve", json={"notes": "verified with customer"}, headers=ap)
    assert done.status_code == 200 and done.json()["status"] == "APPROVED" and done.json()["reviewer_email"] == "approver@x.io"
    assert client.get(f"/api/v1/refunds/{ref_id}", headers=op).json()["status"] == "COMPLETED"
    p = client.get(f"/api/v1/payments/{pid}", headers=op).json()
    assert (p["status"], p["refunded_paise"]) == ("PARTIALLY_REFUNDED", 4000)
    assert client.post(f"/api/v1/approvals/{req_id}/approve", headers=ap).status_code == 409           # single-use


def test_default_refund_is_the_remaining_balance_and_overrefund_is_refused(client):
    op = login(client, "op@x.io")
    pid = new_payment(client, op, amount=10_000).json()["payment_id"]
    _refund(client, op, pid, 6000)
    full = _refund(client, op, pid)                                                   # no amount -> remaining 4000
    assert full.status_code == 202 and full.json()["amount_paise"] == 4000
    assert _refund(client, op, pid, 1).status_code == 422


def test_personal_approval_limit_and_admin_override(client):
    op = login(client, "op@x.io")
    pid = new_payment(client, op, amount=50_000).json()["payment_id"]
    rid = _refund(client, op, pid, 50_000).json()["approval_request_id"]
    assert client.post(f"/api/v1/approvals/{rid}/approve", headers=login(client, "small@x.io")).status_code == 403     # 5,000 limit
    assert client.post(f"/api/v1/approvals/{rid}/approve", headers=login(client, "admin@x.io")).status_code == 200


def test_four_eyes_for_admin_who_requested(client):
    admin = login(client, "admin@x.io")
    pid = new_payment(client, admin).json()["payment_id"]
    rid = _refund(client, admin, pid, 1000).json()["approval_request_id"]
    r = client.post(f"/api/v1/approvals/{rid}/approve", headers=admin)
    assert r.status_code == 403 and "four-eyes" in r.json()["detail"]


def test_rejection_needs_reason_and_blocks_execution(client):
    op, ap = login(client, "op@x.io"), login(client, "approver@x.io")
    pid = new_payment(client, op).json()["payment_id"]
    j = _refund(client, op, pid, 1000).json()
    assert client.post(f"/api/v1/approvals/{j['approval_request_id']}/reject", json={}, headers=ap).status_code == 422
    ok = client.post(f"/api/v1/approvals/{j['approval_request_id']}/reject", json={"reason": "not eligible"}, headers=ap)
    assert ok.status_code == 200 and ok.json()["status"] == "REJECTED"
    assert client.get(f"/api/v1/refunds/{j['refund_id']}", headers=op).json()["status"] == "REJECTED"
    assert client.get(f"/api/v1/payments/{pid}", headers=op).json()["refunded_paise"] == 0


def test_refund_of_unpaid_payment_is_409(client):
    op = login(client, "op@x.io")
    pid = new_payment(client, op, sandbox_scenario="DECLINE_BANK").json()["payment_id"]
    assert _refund(client, op, pid, 100).status_code == 409


def test_routing_policy_change_needs_approval(client):
    op, ap = login(client, "op@x.io"), login(client, "approver@x.io")
    assert client.post("/api/v1/config/routing-policy/proposals", json={"strategy": "cost", "weights": {"cost": 0.9}}, headers=op).status_code == 422
    r = client.post("/api/v1/config/routing-policy/proposals", json={"strategy": "cost", "reason": "cheaper"}, headers=op)
    assert r.status_code == 202
    assert client.get("/api/v1/routing/policy", headers=op).json()["active"]["strategy"] == "balanced"          # unchanged until approved
    assert client.post(f"/api/v1/approvals/{r.json()['approval_request_id']}/approve", headers=ap).status_code == 200
    pol = client.get("/api/v1/routing/policy", headers=op).json()
    assert pol["active"]["strategy"] == "cost" and pol["active"]["version"] == 2
    assert client.get("/api/v1/routing/recommendation", headers=op).json()["strategy"] == "cost"


# ───────────────────────── ops endpoints ─────────────────────────
def test_webhook_registration_secret_and_ssrf(client, monkeypatch):
    op = login(client, "op@x.io")
    r = client.post("/api/v1/webhooks", json={"url": "https://merchant.example/hook", "event_types": ["payment.succeeded"]}, headers=op)
    assert r.status_code == 201 and r.json()["signing_secret"].startswith("whsec_")
    assert r.json()["signing_secret"] not in client.get("/api/v1/webhooks", headers=op).text
    monkeypatch.setenv("ALLOW_PRIVATE_WEBHOOKS", "false")
    reset_settings_cache()
    assert client.post("/api/v1/webhooks", json={"url": "http://169.254.169.254/latest"}, headers=op).status_code == 422
    assert client.post("/api/v1/webhooks", json={"url": "https://merchant.example/h"}, headers=login(client, "viewer@x.io")).status_code == 403


def test_reconciliation_endpoints(client, sims):
    op = login(client, "op@x.io")
    pid = new_payment(client, op).json()["payment_id"]
    prov = client.get(f"/api/v1/payments/{pid}", headers=op).json()["provider_id"]
    sims[prov].tamper(pid, amount_paise=1)
    run = client.post("/api/v1/reconciliation/run", json={"provider_id": prov}, headers=op).json()
    assert run["status"] == "COMPLETED" and run["mismatch_rows"] == 1
    cases = client.get("/api/v1/reconciliation/cases", headers=op).json()
    assert "AMOUNT_MISMATCH" in {c["case_type"] for c in cases}
    cid = next(c["case_id"] for c in cases if c["case_type"] == "AMOUNT_MISMATCH")
    assert client.post(f"/api/v1/reconciliation/cases/{cid}/resolve", json={"resolution": "bank confirmed typo"}, headers=login(client, "viewer@x.io")).status_code == 403
    assert client.post(f"/api/v1/reconciliation/cases/{cid}/resolve", json={"resolution": "bank confirmed typo"}, headers=op).status_code == 200
    assert client.post("/api/v1/reconciliation/run", json={"provider_id": "nope"}, headers=op).status_code == 404
    bad = client.post("/api/v1/reconciliation/import", json={"csv": "x,y\n1,2"}, headers=op)
    assert bad.status_code == 422


def test_providers_and_analytics(client):
    op = login(client, "op@x.io")
    new_payment(client, op)
    provs = client.get("/api/v1/providers", headers=op).json()
    assert {p["provider_id"] for p in provs} == {"alpha", "beta", "gamma"} and all("circuit" in p for p in provs)
    s = client.get("/api/v1/analytics/summary", headers=op).json()
    assert s["total_transactions"] == 1 and s["success_rate"] == 100.0
    rec = client.get("/api/v1/routing/recommendation?strategy=cost&currency=INR&method=UPI", headers=op).json()
    assert rec["recommended_provider"]["provider_id"] == "gamma"
    assert client.get("/api/v1/routing/recommendation?currency=EUR&method=Wallet&strategy=cost", headers=op).json()["recommended_provider"]["provider_id"] == "alpha"


def test_provider_admin_actions(client):
    assert client.patch("/api/v1/providers/beta", json={"enabled": False}, headers=login(client, "op@x.io")).status_code == 403
    assert client.patch("/api/v1/providers/beta", json={"enabled": False}, headers=login(client, "admin@x.io")).status_code == 200
    op = login(client, "op@x.io")
    assert client.get("/api/v1/routing/recommendation?strategy=speed", headers=op).json()["recommended_provider"]["provider_id"] != "beta"


# ───────────────────────── platform hygiene ─────────────────────────
def test_request_id_and_security_headers(client):
    r = client.get("/health", headers={"X-Request-ID": "trace-123"})
    assert r.headers["x-request-id"] == "trace-123" and r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
    assert client.get("/api/v1/health").json()["services"]["cpp_engine"] == "ok"


def test_unhandled_errors_never_leak_internals(client, monkeypatch):
    from app.services import analytics
    monkeypatch.setattr(analytics, "summary", lambda s: (_ for _ in ()).throw(RuntimeError("secret db password hunter2")))
    r = client.get("/api/v1/analytics/summary", headers=login(client, "op@x.io"))
    assert r.status_code == 500 and "hunter2" not in r.text and "Traceback" not in r.text and r.json()["request_id"]


def test_global_rate_limit(sims, inline, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "5")
    reset_settings_cache()
    from app.main import create_app
    _mk_user("op@x.io", "OPERATOR")
    c = TestClient(create_app(), raise_server_exceptions=False)
    h = login(c, "op@x.io")
    codes = [c.get("/api/v1/payments", headers=h).status_code for _ in range(8)]
    assert 429 in codes and codes[-1] == 429
    assert c.get("/health").status_code == 200                                     # health checks are never throttled


def test_metrics_endpoint(client):
    new_payment(client, login(client, "op@x.io"))
    text = client.get("/metrics").text
    assert 'payshield_payments_total{status="SUCCEEDED"} 1' in text and "payshield_circuit_open" in text


def test_dead_letter_replay_for_unknown_outcome(client, sims):
    from app.services import orchestrator
    from tests.conftest import make_payment
    for s in sims.values():
        s.lookup_down = True
    pid = make_payment(scenario="TIMEOUT_AFTER_SUCCESS")
    orchestrator.process_payment(pid, force=True)
    for _ in range(5):
        orchestrator.resolve_unknown(pid, force=True)
    for s in sims.values():
        s.lookup_down = False
    op = login(client, "op@x.io")
    items = client.get("/api/v1/dead-letters", headers=op).json()
    assert items and items[0]["source"] == "RECOVERY"
    assert client.post(f"/api/v1/dead-letters/{items[0]['id']}/replay", headers=op).status_code == 200
    assert client.get(f"/api/v1/payments/{pid}", headers=op).json()["status"] == "SUCCEEDED"
    assert client.post(f"/api/v1/dead-letters/{items[0]['id']}/replay", headers=op).status_code == 409
