from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.common import clamp_limit, not_found, row
from app.db import get_session
from app.dispatch import get_dispatcher
from app.models import DeadLetter, OutboxEvent, WebhookDelivery, WebhookEndpoint
from app.security import Principal, require
from app.services import dlq, webhooks
from app.services.audit import record_audit

router = APIRouter(tags=["webhooks & events"])


class WebhookCreate(BaseModel):
    url: str = Field(min_length=10, max_length=2000)
    description: str = Field(default="", max_length=120)
    event_types: list[str] = Field(default_factory=list, max_length=30)


@router.post("/webhooks", status_code=201)
def create_webhook(body: WebhookCreate, session: Session = Depends(get_session), p: Principal = Depends(require("webhooks:manage"))):
    try:
        ep, secret = webhooks.create_endpoint(session, url=body.url, description=body.description, event_types=body.event_types, actor=p.email)
    except webhooks.UnsafeWebhookUrl as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {**webhooks.public_view(ep), "signing_secret": secret, "warning": "Copy the signing secret now; it is shown only once."}


@router.get("/webhooks")
def list_webhooks(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    return [webhooks.public_view(e) for e in session.scalars(select(WebhookEndpoint).order_by(WebhookEndpoint.id.desc()))]


@router.patch("/webhooks/{endpoint_id}")
def toggle_webhook(endpoint_id: int, enabled: bool = Query(...), session: Session = Depends(get_session), p: Principal = Depends(require("webhooks:manage"))):
    ep = session.get(WebhookEndpoint, endpoint_id)
    if not ep:
        raise not_found("Webhook endpoint")
    ep.enabled = enabled
    record_audit(session, "WEBHOOK_ENABLED" if enabled else "WEBHOOK_DISABLED", "webhook_endpoint", endpoint_id, {}, actor=p.email, role=p.role)
    return webhooks.public_view(ep)


@router.get("/webhooks/deliveries")
def list_deliveries(status: str | None = None, limit: int = Query(default=100, ge=1, le=500),
                    session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    q = select(WebhookDelivery, WebhookEndpoint.url).join(WebhookEndpoint, WebhookEndpoint.id == WebhookDelivery.endpoint_id)
    if status:
        q = q.where(WebhookDelivery.status == status)
    out = []
    for d, url in session.execute(q.order_by(WebhookDelivery.id.desc()).limit(clamp_limit(limit, 500))):
        out.append({"id": d.id, "endpoint_id": d.endpoint_id, "url": url, "event_type": d.event_type, "event_id": str(d.event_id) if d.event_id else None,
                    "status": d.status, "attempts": d.attempts, "last_http_status": d.last_http_status, "last_error": d.last_error,
                    "replay_of": d.replay_of, "created_at": d.created_at, "delivered_at": d.delivered_at, "next_attempt_at": d.next_attempt_at})
    return out


@router.post("/webhooks/deliveries/{delivery_id}/retry")
def retry_delivery(delivery_id: int, session: Session = Depends(get_session), p: Principal = Depends(require("webhooks:manage"))):
    """v1-compatible: re-queue a failed delivery. For an already-delivered one use /replay (creates a new linked delivery)."""
    d = session.get(WebhookDelivery, delivery_id)
    if not d or d.status not in ("FAILED", "RETRY", "DEAD"):
        raise HTTPException(status_code=409, detail="Delivery not found or is not eligible for manual retry")
    from app.services import events
    d.status, d.attempts, d.next_attempt_at, d.last_error = "RETRY", 0, events.utcnow(), None
    record_audit(session, "WEBHOOK_DELIVERY_RETRIED", "webhook_delivery", delivery_id, {}, actor=p.email, role=p.role)
    session.commit()
    get_dispatcher().deliver_webhooks()
    return {"delivery_id": delivery_id, "status": "RETRY"}


@router.post("/webhooks/deliveries/{delivery_id}/replay", status_code=201)
def replay_delivery(delivery_id: int, session: Session = Depends(get_session), p: Principal = Depends(require("webhooks:manage"))):
    try:
        new = webhooks.replay(session, delivery_id, p.email)
    except KeyError:
        raise not_found("Delivery")
    nid = new.id
    session.commit()
    get_dispatcher().deliver_webhooks()
    return {"delivery_id": nid, "replay_of": delivery_id, "status": "PENDING"}


# ───────────────────────── events & DLQ ─────────────────────────
@router.get("/events/outbox")
def outbox(status: str | None = None, event_type: str | None = None, limit: int = Query(default=100, ge=1, le=500),
           session: Session = Depends(get_session), _: Principal = Depends(require("audit:read"))):
    q = select(OutboxEvent)
    if status:
        q = q.where(OutboxEvent.status == status)
    if event_type:
        q = q.where(OutboxEvent.event_type == event_type)
    stats = dict(session.execute(select(OutboxEvent.status, func.count()).group_by(OutboxEvent.status)).all())
    return {"stats": stats, "events": [row(e, exclude=("lease_expires_at",)) for e in session.scalars(q.order_by(OutboxEvent.id.desc()).limit(clamp_limit(limit, 500)))]}


@router.get("/dead-letters")
def list_dlq(status: str | None = "OPEN", source: str | None = None, limit: int = Query(default=100, ge=1, le=500),
             session: Session = Depends(get_session), _: Principal = Depends(require("audit:read"))):
    q = select(DeadLetter)
    if status:
        q = q.where(DeadLetter.status == status)
    if source:
        q = q.where(DeadLetter.source == source)
    return [row(d) for d in session.scalars(q.order_by(DeadLetter.id.desc()).limit(clamp_limit(limit, 500)))]


@router.post("/dead-letters/{dlq_id}/replay")
def replay_dlq(dlq_id: int, session: Session = Depends(get_session), p: Principal = Depends(require("webhooks:manage"))):
    try:
        result = dlq.replay(session, dlq_id, p.email)
    except KeyError:
        raise not_found("Dead-letter item")
    except dlq.DlqError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    session.commit()
    d = get_dispatcher()
    for action, ref in result["after_commit"]:
        {"webhooks": lambda r: d.deliver_webhooks(), "relay": lambda r: d.relay_outbox(), "resolve": d.resolve,
         "resolve_refund": lambda r: None}[action](ref)
    return {"id": dlq_id, "status": "REPLAYED", "source": result["source"]}


class DiscardIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


@router.post("/dead-letters/{dlq_id}/discard")
def discard_dlq(dlq_id: int, body: DiscardIn, session: Session = Depends(get_session), p: Principal = Depends(require("webhooks:manage"))):
    try:
        return dlq.discard(session, dlq_id, p.email, body.reason)
    except KeyError:
        raise not_found("Dead-letter item")
    except dlq.DlqError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
