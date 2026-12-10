"""Outbound webhooks: HMAC signing (legacy + timestamped), SSRF-safe endpoint validation, leased delivery with exponential
backoff, dead-lettering, replay, and a receiver-side verification helper. Payloads never contain customer PII."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
from urllib.parse import urlparse

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import EventType
from app.db import session_scope
from app.logging_setup import log
from app.models import WebhookDelivery, WebhookEndpoint
from app.services import events
from app.services.audit import record_audit

logger = logging.getLogger("payshield.webhooks")
LEASE_SECONDS = 60
SIGNATURE_TOLERANCE_SECONDS = 300
_transport: httpx.BaseTransport | None = None          # tests inject httpx.MockTransport


def set_transport(t: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = t


class UnsafeWebhookUrl(ValueError):
    pass


# ───────────────────────── signing ─────────────────────────
def sign_legacy(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def sign_v2(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def build_headers(secret: str, body: bytes, *, event_id: str, event_type: str, delivery_id: int, timestamp: int | None = None) -> dict:
    ts = timestamp or int(events.utcnow().timestamp())
    return {"Content-Type": "application/json", "User-Agent": "PayShield-Webhook/2.0",
            "X-PayShield-Signature": sign_legacy(secret, body),            # v1-compatible
            "X-PayShield-Signature-V2": sign_v2(secret, ts, body),         # replay-protected
            "X-PayShield-Timestamp": str(ts), "X-PayShield-Event-Id": event_id,
            "X-PayShield-Event": event_type, "X-PayShield-Delivery": str(delivery_id)}


def verify_signature(secret: str, body: bytes, v2_header: str, *, now: int | None = None,
                     tolerance: int = SIGNATURE_TOLERANCE_SECONDS) -> bool:
    """What a merchant's receiver should run. Constant-time compare plus a freshness window against replay."""
    try:
        parts = dict(p.split("=", 1) for p in v2_header.split(","))
        ts, sig = int(parts["t"]), parts["v1"]
    except (KeyError, ValueError):
        return False
    if abs((now or int(events.utcnow().timestamp())) - ts) > tolerance:
        return False
    return hmac.compare_digest(sig, sign_v2(secret, ts, body).split("v1=", 1)[1])


# ───────────────────────── SSRF protection ─────────────────────────
def _blocked(ip: ipaddress._BaseAddress) -> bool:
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def validate_url(url: str) -> str:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise UnsafeWebhookUrl("webhook URL must be http(s) with a hostname")
    if u.username or u.password:
        raise UnsafeWebhookUrl("credentials in webhook URLs are not allowed")
    if get_settings().allow_private_webhooks:
        return url
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeWebhookUrl(f"cannot resolve host: {u.hostname}") from exc
    for info in infos:
        if _blocked(ipaddress.ip_address(info[4][0])):
            raise UnsafeWebhookUrl("webhook URL resolves to a private, loopback or link-local address")
    return url


# ───────────────────────── endpoints ─────────────────────────
def create_endpoint(session: Session, *, url: str, description: str = "", event_types: list[str] | None = None, actor: str = "system") -> tuple[WebhookEndpoint, str]:
    validate_url(url)
    secret = "whsec_" + secrets.token_urlsafe(32)
    ep = WebhookEndpoint(url=url, description=description[:120], secret=secret, event_types=event_types or [], created_by=actor)
    session.add(ep)
    session.flush()
    record_audit(session, "WEBHOOK_ENDPOINT_CREATED", "webhook_endpoint", ep.id, {"url": url}, actor=actor)
    return ep, secret                                  # the secret is shown once, at creation


def public_view(ep: WebhookEndpoint) -> dict:
    return {"id": ep.id, "url": ep.url, "description": ep.description, "enabled": ep.enabled, "event_types": ep.event_types,
            "secret_hint": "…" + ep.secret[-4:], "created_at": ep.created_at}


# ───────────────────────── delivery ─────────────────────────
def claim_due(limit: int = 50, now: dt.datetime | None = None) -> list[int]:
    """Lease due deliveries (FOR UPDATE SKIP LOCKED) so concurrent workers never send the same delivery twice."""
    now = now or events.utcnow()
    with session_scope() as s:
        rows = s.scalars(select(WebhookDelivery).where(
            or_(WebhookDelivery.status.in_(("PENDING", "RETRY")) & (WebhookDelivery.next_attempt_at <= now),
                (WebhookDelivery.status == "PROCESSING") & (WebhookDelivery.lease_expires_at < now)))
            .order_by(WebhookDelivery.id).limit(limit).with_for_update(skip_locked=True)).all()
        for d in rows:
            d.status, d.lease_expires_at = "PROCESSING", now + dt.timedelta(seconds=LEASE_SECONDS)
        return [d.id for d in rows]


def deliver(delivery_id: int, now: dt.datetime | None = None) -> str:
    cfg = get_settings()
    now = now or events.utcnow()
    with session_scope() as s:
        d = s.get(WebhookDelivery, delivery_id)
        if d is None or d.status not in ("PROCESSING", "PENDING", "RETRY"):
            return d.status if d else "MISSING"
        ep = s.get(WebhookEndpoint, d.endpoint_id)
        body = json.dumps(d.payload, separators=(",", ":"), sort_keys=True).encode()
        headers = build_headers(ep.secret, body, event_id=str(d.event_id or d.payload.get("event_id", "")), event_type=d.event_type, delivery_id=d.id)
        url, enabled = ep.url, ep.enabled
    status_code, error = None, None
    if not enabled:
        error = "endpoint disabled"
    else:
        try:
            validate_url(url)                                      # re-validated at send time (DNS may have changed)
            with httpx.Client(timeout=cfg.webhook_timeout_seconds, follow_redirects=False, transport=_transport) as c:
                r = c.post(url, content=body, headers=headers)
            status_code = r.status_code
            if not 200 <= status_code < 300:
                error = f"HTTP {status_code}"
        except UnsafeWebhookUrl as exc:
            error = f"blocked: {exc}"
        except httpx.HTTPError as exc:
            error = f"{type(exc).__name__}: {str(exc)[:150]}"
    with session_scope() as s:
        d = s.get(WebhookDelivery, delivery_id)
        d.attempts += 1
        d.last_http_status, d.last_error, d.lease_expires_at = status_code, error, None
        if error is None:
            d.status, d.delivered_at = "DELIVERED", now
        elif d.attempts >= cfg.webhook_max_attempts:
            d.status = "DEAD"
            events.dead_letter(s, "WEBHOOK", str(d.id), {"endpoint_id": d.endpoint_id, "event_type": d.event_type, "event_id": str(d.event_id)}, error, d.attempts)
            events.emit(s, EventType.WEBHOOK_DELIVERY_FAILED, "webhook_delivery", str(d.id),
                        {"delivery_id": d.id, "endpoint_id": d.endpoint_id, "attempts": d.attempts}, dedupe_key=f"webhook-dead:{d.id}")
        else:
            d.status = "RETRY"
            d.next_attempt_at = now + dt.timedelta(seconds=events.backoff_seconds(d.attempts, cfg.retry_base_seconds, cfg.retry_max_seconds))
        log(logger, logging.INFO, "webhook attempt", delivery_id=d.id, status=d.status, http=status_code)
        return d.status


def process_due(limit: int = 50, now: dt.datetime | None = None) -> dict:
    result: dict[str, int] = {}
    for did in claim_due(limit, now):
        st = deliver(did, now)
        result[st] = result.get(st, 0) + 1
    return result


def replay(session: Session, delivery_id: int, actor: str) -> WebhookDelivery:
    """Manual redelivery: a NEW delivery row linked to the original; the receiver dedupes on X-PayShield-Event-Id."""
    orig = session.get(WebhookDelivery, delivery_id)
    if orig is None:
        raise KeyError(delivery_id)
    new = WebhookDelivery(endpoint_id=orig.endpoint_id, event_id=orig.event_id, event_type=orig.event_type, payload=orig.payload,
                          status="PENDING", replay_of=orig.id)
    session.add(new)
    session.flush()
    record_audit(session, "WEBHOOK_REPLAYED", "webhook_delivery", new.id, {"replay_of": orig.id}, actor=actor)
    return new
