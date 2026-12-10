import datetime as dt
import json

import httpx
import pytest
from sqlalchemy import func, select

from app.db import session_scope
from app.models import DeadLetter, OutboxEvent, WebhookDelivery
from app.services import events, orchestrator, webhooks
from tests.conftest import make_payment


@pytest.fixture
def receiver():
    """A fake merchant server: records every request, answers with a configurable status."""
    box = {"status": 200, "requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        box["requests"].append(request)
        return httpx.Response(box["status"])
    webhooks.set_transport(httpx.MockTransport(handler))
    yield box
    webhooks.set_transport(None)


def endpoint(types=None, url="https://merchant.example/hooks"):
    with session_scope() as s:
        ep, secret = webhooks.create_endpoint(s, url=url, event_types=types, actor="admin@x")
        return ep.id, secret


def run_payment():
    pid = make_payment(email="secret.person@example.com")
    orchestrator.process_payment(pid, force=True)
    while events.relay_batch()["claimed"]:
        pass
    return pid


def deliveries():
    with session_scope() as s:
        rows = s.scalars(select(WebhookDelivery).order_by(WebhookDelivery.id)).all()
        s.expunge_all()
        return rows


def test_signature_roundtrip_tamper_and_replay_window():
    body, secret = b'{"a":1}', "whsec_x"
    hdr = webhooks.sign_v2(secret, 1_000, body)
    assert webhooks.verify_signature(secret, body, hdr, now=1_100)
    assert not webhooks.verify_signature(secret, b'{"a":2}', hdr, now=1_100)          # tampered body
    assert not webhooks.verify_signature("other", body, hdr, now=1_100)               # wrong secret
    assert not webhooks.verify_signature(secret, body, hdr, now=1_000 + 301)          # stale -> replay refused
    assert not webhooks.verify_signature(secret, body, "garbage")
    assert webhooks.sign_legacy(secret, body).startswith("sha256=")


def test_events_fan_out_and_deliver_with_verifiable_signature(sims, receiver):
    _, secret = endpoint()
    run_payment()
    got = {d.event_type for d in deliveries()}
    assert {"payment.created", "payment.succeeded"} <= got
    assert not any(t in got for t in ("webhook.delivery_failed", "circuit.opened"))
    assert webhooks.process_due()["DELIVERED"] == len(deliveries())
    req = next(r for r in receiver["requests"] if r.headers["x-payshield-event"] == "payment.succeeded")
    assert webhooks.verify_signature(secret, req.content, req.headers["x-payshield-signature-v2"])
    assert req.headers["x-payshield-signature"] == webhooks.sign_legacy(secret, req.content)
    assert req.headers["x-payshield-event-id"]


def test_payload_has_no_customer_pii(sims, receiver):
    endpoint()
    run_payment()
    webhooks.process_due()
    for r in receiver["requests"]:
        text = r.content.decode().lower()
        assert "secret.person" not in text and "test customer" not in text and "@" not in text


def test_subscription_filter(sims, receiver):
    endpoint(types=["payment.failed"])
    run_payment()
    assert deliveries() == []


def test_fanout_is_idempotent_per_event(sims, receiver):
    endpoint()
    run_payment()
    n = len(deliveries())
    with session_scope() as s:
        for ev in s.scalars(select(OutboxEvent)):
            events.webhook_fanout(s, ev)               # redelivery of every event
    assert len(deliveries()) == n


def test_retry_with_backoff_then_dead_letter_without_feedback_loop(sims, receiver):
    endpoint()
    run_payment()
    receiver["status"] = 500
    start = len(deliveries())
    now = dt.datetime.now(dt.timezone.utc)
    for _ in range(3):                                   # WEBHOOK_MAX_ATTEMPTS=3
        webhooks.process_due(now=now)
        now += dt.timedelta(minutes=10)
    ds = deliveries()
    assert all(d.status == "DEAD" and d.attempts == 3 and d.last_http_status == 500 for d in ds)
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(DeadLetter).where(DeadLetter.source == "WEBHOOK")) == start
        assert s.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.event_type == "WEBHOOK_DELIVERY_FAILED")) == start
    while events.relay_batch()["claimed"]:
        pass
    assert len(deliveries()) == start                    # the failure events were NOT themselves fanned out


def test_retry_state_between_attempts(sims, receiver):
    endpoint()
    run_payment()
    receiver["status"] = 503
    now = dt.datetime.now(dt.timezone.utc)
    webhooks.process_due(now=now)
    assert all(d.status == "RETRY" and d.next_attempt_at > now for d in deliveries())
    assert webhooks.process_due(now=now) == {}           # not due yet
    receiver["status"] = 200
    assert set(webhooks.process_due(now=now + dt.timedelta(minutes=10))) == {"DELIVERED"}


def test_replay_creates_linked_delivery(sims, receiver):
    endpoint()
    run_payment()
    webhooks.process_due()
    first = deliveries()[0]
    with session_scope() as s:
        new = webhooks.replay(s, first.id, actor="op@x")
        new_id = new.id
    assert webhooks.process_due()["DELIVERED"] == 1
    d = next(x for x in deliveries() if x.id == new_id)
    assert d.replay_of == first.id and d.event_id == first.event_id


def test_concurrent_workers_claim_disjoint_deliveries(sims, receiver):
    endpoint()
    run_payment()
    a, b = webhooks.claim_due(limit=2), webhooks.claim_due(limit=100)
    assert a and not set(a) & set(b)


def test_expired_lease_is_reclaimed_after_worker_crash(sims, receiver):
    endpoint()
    run_payment()
    claimed = webhooks.claim_due()
    assert webhooks.claim_due() == []
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=120)
    assert set(webhooks.claim_due(now=later)) == set(claimed)


def test_network_error_is_retried(sims):
    def boom(request):
        raise httpx.ConnectError("refused")
    webhooks.set_transport(httpx.MockTransport(boom))
    try:
        endpoint()
        run_payment()
        webhooks.process_due()
        assert all(d.status == "RETRY" and "ConnectError" in d.last_error for d in deliveries())
    finally:
        webhooks.set_transport(None)


@pytest.mark.parametrize("url", ["http://127.0.0.1/hook", "http://localhost:8000/x", "http://169.254.169.254/latest/meta-data",
                                 "http://10.0.0.5/x", "ftp://example.com/x", "http://user:pw@example.com/x", "file:///etc/passwd"])
def test_ssrf_protection_blocks_internal_targets(url, monkeypatch):
    monkeypatch.setenv("ALLOW_PRIVATE_WEBHOOKS", "false")
    from app.config import reset_settings_cache
    reset_settings_cache()
    with pytest.raises(webhooks.UnsafeWebhookUrl):
        with session_scope() as s:
            webhooks.create_endpoint(s, url=url)


def test_secret_is_only_shown_at_creation(sims):
    ep_id, secret = endpoint()
    with session_scope() as s:
        from app.models import WebhookEndpoint
        view = webhooks.public_view(s.get(WebhookEndpoint, ep_id))
    assert secret not in json.dumps(view, default=str) and view["secret_hint"].startswith("…")
