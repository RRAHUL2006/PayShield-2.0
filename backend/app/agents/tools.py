"""The ONLY things an agent can do. Each tool: validates its arguments, checks the invoking user's permission, runs deterministic
service code, and returns sanitised data. There is deliberately no tool that approves, executes, settles or edits a financial record.

Write-capable tools create REQUESTS (refund request, routing proposal) attributed to the HUMAN who invoked the agent, so the
four-eyes rule still stops that same human from approving what their agent asked for.
"""
from __future__ import annotations

import contextvars
import dataclasses
import logging
import time
from typing import Callable

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import func, select

from app.agents import kb
from app.agents.safety import clean, valid_id
from app.constants import PaymentStatus
from app.db import session_scope
from app.models import (CircuitBreakerState, DeadLetter, FailureReason, OutboxEvent, Payment, PaymentAttempt, PaymentEvent,
                        ReconciliationCase, Refund, WebhookDelivery)
from app.security import Principal, can
from app.services import analytics, circuit_breaker, config_changes, events, payments as pay_svc, refunds as refund_svc, routing, webhooks
from app.services.audit import record_audit

logger = logging.getLogger("payshield.agents.tools")


@dataclasses.dataclass
class Runtime:
    principal: Principal
    calls: list[dict] = dataclasses.field(default_factory=list)


_runtime: contextvars.ContextVar[Runtime | None] = contextvars.ContextVar("agent_runtime", default=None)


def set_runtime(rt: Runtime | None):
    return _runtime.set(rt)


def reset_runtime(token) -> None:
    _runtime.reset(token)


def get_runtime() -> Runtime:
    rt = _runtime.get()
    if rt is None:
        raise RuntimeError("tools can only run inside an agent runtime")
    return rt


class _Id(BaseModel):
    @staticmethod
    def _check(v: str) -> str:
        if not valid_id(v):
            raise ValueError("invalid identifier")
        return v


class NoArgs(BaseModel):
    pass


class PaymentIdArgs(_Id):
    payment_id: str

    @field_validator("payment_id")
    @classmethod
    def _v(cls, v): return cls._check(v)


class RefundIdArgs(_Id):
    refund_id: str

    @field_validator("refund_id")
    @classmethod
    def _v(cls, v): return cls._check(v)


class FailuresArgs(BaseModel):
    limit: int = Field(default=20, ge=1, le=50)
    hours: int = Field(default=24, ge=1, le=720)


class RoutingArgs(BaseModel):
    strategy: str | None = Field(default=None, pattern="^(reliability|speed|cost|balanced|adaptive)$")
    currency: str = Field(default="INR", pattern="^(INR|USD|EUR)$")
    method: str = Field(default="UPI", pattern="^(UPI|Card|Net Banking|Wallet)$")


class CasesArgs(BaseModel):
    status: str = Field(default="ACTIVE", pattern="^(ACTIVE|OPEN|ESCALATED|AUTO_RESOLVED|RESOLVED|DISMISSED)$")
    limit: int = Field(default=20, ge=1, le=50)


class KbArgs(BaseModel):
    query: str = Field(min_length=2, max_length=300)


class RefundRequestArgs(_Id):
    payment_id: str
    amount_paise: int = Field(gt=0, le=100_000_000)
    reason: str = Field(default="requested via agent", max_length=300)

    @field_validator("payment_id")
    @classmethod
    def _v(cls, v): return cls._check(v)


class RoutingProposalArgs(BaseModel):
    strategy: str = Field(pattern="^(reliability|speed|cost|balanced|adaptive)$")
    reason: str = Field(default="", max_length=300)


class DeliveryArgs(BaseModel):
    delivery_id: int = Field(gt=0)


@dataclasses.dataclass
class ToolSpec:
    name: str
    description: str
    permission: str
    schema: type[BaseModel]
    fn: Callable
    writes: bool = False


REGISTRY: dict[str, ToolSpec] = {}


def tool(name: str, description: str, permission: str, schema: type[BaseModel], writes: bool = False):
    def deco(fn):
        REGISTRY[name] = ToolSpec(name, description, permission, schema, fn, writes)
        return fn
    return deco


# ───────────────────────── read tools ─────────────────────────
@tool("get_payment", "Get a payment's status, attempts, recent events, failure reason, refunds and open reconciliation cases (no personal data).",
      "payments:read", PaymentIdArgs)
def get_payment(a: PaymentIdArgs) -> dict:
    with session_scope() as s:
        p = s.scalars(select(Payment).where(Payment.payment_id == a.payment_id)).first()
        if not p:
            return {"error": "payment not found"}
        attempts = s.scalars(select(PaymentAttempt).where(PaymentAttempt.payment_id == a.payment_id).order_by(PaymentAttempt.attempt_number)).all()
        evs = s.scalars(select(PaymentEvent).where(PaymentEvent.payment_id == a.payment_id).order_by(PaymentEvent.id.desc()).limit(10)).all()
        fr = s.scalars(select(FailureReason).where(FailureReason.payment_id == a.payment_id).order_by(FailureReason.id.desc())).first()
        refs = s.scalars(select(Refund).where(Refund.payment_id == a.payment_id)).all()
        cases = s.scalars(select(ReconciliationCase).where(ReconciliationCase.payment_id == a.payment_id,
                                                           ReconciliationCase.status.in_(["OPEN", "ESCALATED"]))).all()
        return {"payment_id": p.payment_id, "status": p.status, "amount_paise": p.amount_paise, "currency": p.currency, "method": p.method,
                "provider_id": p.provider_id, "attempt_count": p.attempt_count, "failure_code": p.failure_code, "refunded_paise": p.refunded_paise,
                "has_provider_reference": bool(p.provider_reference), "next_retry_at": p.next_retry_at, "created_at": p.created_at, "updated_at": p.updated_at,
                "attempts": [{"n": x.attempt_number, "provider": x.provider_id, "status": x.status, "failure_code": x.failure_code,
                              "category": x.failure_category, "retryable": x.retryable, "latency_ms": x.latency_ms} for x in attempts],
                "recent_events": [{"type": e.event_type, "from": e.previous_status, "to": e.new_status, "at": e.created_at} for e in evs],
                "failure_reason": {"code": fr.failure_code, "category": fr.category, "retryable": fr.retryable, "description": fr.description} if fr else None,
                "refunds": [{"refund_id": r.refund_id, "status": r.status, "amount_paise": r.amount_paise, "failure_reason": r.failure_reason} for r in refs],
                "open_cases": [{"case_id": c.case_id, "type": c.case_type, "status": c.status} for c in cases]}


@tool("list_recent_failures", "List recently failed or uncertain payments with counts by failure code and provider.", "payments:read", FailuresArgs)
def list_recent_failures(a: FailuresArgs) -> dict:
    since = events.utcnow() - __import__("datetime").timedelta(hours=a.hours)
    with session_scope() as s:
        rows = s.scalars(select(Payment).where(Payment.status.in_(["FAILED", "REQUIRES_RECONCILIATION"]), Payment.updated_at >= since)
                         .order_by(Payment.updated_at.desc()).limit(a.limit)).all()
        by_code = dict(s.execute(select(Payment.failure_code, func.count()).where(Payment.status == "FAILED", Payment.updated_at >= since)
                                 .group_by(Payment.failure_code)).all())
        by_provider = dict(s.execute(select(Payment.provider_id, func.count()).where(Payment.status == "FAILED", Payment.updated_at >= since)
                                     .group_by(Payment.provider_id)).all())
        return {"window_hours": a.hours, "count": len(rows), "by_failure_code": {str(k): v for k, v in by_code.items()},
                "by_provider": {str(k): v for k, v in by_provider.items()},
                "payments": [{"payment_id": p.payment_id, "status": p.status, "failure_code": p.failure_code, "provider_id": p.provider_id,
                              "amount_paise": p.amount_paise, "attempts": p.attempt_count} for p in rows]}


@tool("get_provider_status", "Provider health: circuit state, observed success rate and latency, trend.", "payments:read", NoArgs)
def get_provider_status(a: NoArgs) -> dict:
    with session_scope() as s:
        return {"providers": [{k: v for k, v in p.items() if k in ("provider_id", "name", "enabled", "attempts", "succeeded", "unknown_outcomes",
                                                                    "infrastructure_failures", "success_rate", "avg_latency_ms", "p95_latency_ms")}
                              | {"circuit": circuit_breaker.snapshot(s, p["provider_id"])["state"]} for p in analytics.provider_performance(s)]}


@tool("get_routing_recommendation", "Which provider the routing engine would choose now, with scores and exclusions. Does not change anything.",
      "payments:read", RoutingArgs)
def get_routing_recommendation(a: RoutingArgs) -> dict:
    with session_scope() as s:
        try:
            d = routing.select_provider(s, amount_paise=10_000, currency=a.currency, method=a.method, strategy=a.strategy)
        except routing.NoProviderAvailable as exc:
            return {"error": "no eligible provider", "excluded": exc.excluded}
        return {"strategy": d["strategy"], "selected": d["selected"], "ranking": d["ranking"], "excluded": d["excluded"], "explanation": d["explanation"]}


@tool("list_reconciliation_cases", "List reconciliation cases (default: open or escalated).", "payments:read", CasesArgs)
def list_reconciliation_cases(a: CasesArgs) -> dict:
    with session_scope() as s:
        q = select(ReconciliationCase)
        q = q.where(ReconciliationCase.status.in_(["OPEN", "ESCALATED"])) if a.status == "ACTIVE" else q.where(ReconciliationCase.status == a.status)
        rows = s.scalars(q.order_by(ReconciliationCase.id.desc()).limit(a.limit)).all()
        return {"count": len(rows), "cases": [{"case_id": c.case_id, "payment_id": c.payment_id, "type": c.case_type, "status": c.status,
                                                "provider_id": c.provider_id, "internal": c.internal_snapshot, "provider": c.provider_snapshot,
                                                "last_action": (c.history[-1]["detail"] if c.history else None)} for c in rows]}


@tool("get_refund_status", "Status of one refund request and its approval.", "payments:read", RefundIdArgs)
def get_refund_status(a: RefundIdArgs) -> dict:
    with session_scope() as s:
        r = s.scalars(select(Refund).where(Refund.refund_id == a.refund_id)).first()
        if not r:
            return {"error": "refund not found"}
        from app.models import ApprovalRequest
        ap = s.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == r.approval_request_id)).first()
        return {"refund_id": r.refund_id, "payment_id": r.payment_id, "status": r.status, "amount_paise": r.amount_paise, "failure_reason": r.failure_reason,
                "approval": {"request_id": ap.request_id, "status": ap.status, "expires_at": ap.expires_at, "execution_status": ap.execution_status} if ap else None}


@tool("get_webhook_health", "Webhook delivery counts by status and the most recent failures.", "payments:read", NoArgs)
def get_webhook_health(a: NoArgs) -> dict:
    with session_scope() as s:
        counts = dict(s.execute(select(WebhookDelivery.status, func.count()).group_by(WebhookDelivery.status)).all())
        bad = s.scalars(select(WebhookDelivery).where(WebhookDelivery.status.in_(["RETRY", "DEAD", "FAILED"])).order_by(WebhookDelivery.id.desc()).limit(15)).all()
        return {"counts": counts, "recent_failures": [{"delivery_id": d.id, "endpoint_id": d.endpoint_id, "event_type": d.event_type, "status": d.status,
                                                        "attempts": d.attempts, "http_status": d.last_http_status, "error": d.last_error} for d in bad]}


@tool("get_system_health", "Operational health: open circuits, dead-letter queue, outbox backlog, open reconciliation cases, pending approvals, stale payments.",
      "payments:read", NoArgs)
def get_system_health(a: NoArgs) -> dict:
    with session_scope() as s:
        summ = analytics.summary(s)
        stale = s.scalar(select(func.count()).select_from(Payment).where(
            Payment.status.in_(["PROCESSING", "REQUIRES_RECONCILIATION"]), Payment.updated_at < events.utcnow() - __import__("datetime").timedelta(minutes=10)))
        opened = [c.provider_id for c in s.scalars(select(CircuitBreakerState).where(CircuitBreakerState.state != "CLOSED"))]
        return {**{k: summ[k] for k in ("open_reconciliation_cases", "pending_approvals", "unresolved_dead_letters", "outbox_backlog", "webhook_backlog",
                                        "open_circuits", "requires_reconciliation_payments", "success_rate", "total_transactions")},
                "open_circuit_providers": opened, "stale_payments": stale}


@tool("get_analytics_summary", "Totals and rates across all payments.", "payments:read", NoArgs)
def get_analytics_summary(a: NoArgs) -> dict:
    with session_scope() as s:
        out = analytics.summary(s)
        return {k: out[k] for k in out if k not in ("daily", "methods")}


@tool("search_knowledge_base", "Search PayShield runbooks and policies. Use for 'how do I' and 'what is the policy' questions; cite the source.",
      "payments:read", KbArgs)
def search_knowledge_base(a: KbArgs) -> dict:
    with session_scope() as s:
        return {"results": kb.search(s, a.query)}


# ───────────────────────── request-creating tools (human approval still required) ─────────────────────────
@tool("request_refund", "Create a refund REQUEST. Nothing is refunded until a human approver approves it.", "refunds:request", RefundRequestArgs, writes=True)
def request_refund(a: RefundRequestArgs) -> dict:
    rt = get_runtime()
    with session_scope() as s:
        try:
            r, ap, replayed = refund_svc.request_refund(s, a.payment_id, a.amount_paise, reason=a.reason, requested_by=rt.principal.email)
        except pay_svc.PaymentNotFound:
            return {"error": "payment not found"}
        except refund_svc.RefundRejected as exc:
            return {"error": exc.message, "code": exc.code}
        record_audit(s, "AGENT_REFUND_REQUESTED", "refund", r.refund_id, {"via": "agent", "approval_request_id": ap.request_id},
                     actor=rt.principal.email, role=rt.principal.role)
        return {"refund_id": r.refund_id, "status": r.status, "amount_paise": r.amount_paise, "approval_request_id": ap.request_id,
                "note": "Awaiting human approval. The agent cannot approve or execute it."}


@tool("propose_routing_policy", "Propose a routing strategy change. A human approver must approve before it applies.", "config:propose", RoutingProposalArgs, writes=True)
def propose_routing_policy(a: RoutingProposalArgs) -> dict:
    rt = get_runtime()
    with session_scope() as s:
        ap = config_changes.propose_routing_policy(s, strategy=a.strategy, weights=None, requested_by=rt.principal.email, reason=a.reason)
        record_audit(s, "AGENT_CONFIG_PROPOSED", "routing_policy", "active", {"via": "agent", "strategy": a.strategy}, actor=rt.principal.email, role=rt.principal.role)
        return {"approval_request_id": ap.request_id, "status": ap.status, "note": "Awaiting human approval."}


@tool("check_unknown_payment_status", "Ask the PROVIDER what happened to a payment stuck in REQUIRES_RECONCILIATION. Read-only lookup; never re-charges unless the provider proves it did not execute.",
      "payments:retry", PaymentIdArgs, writes=True)
def check_unknown_payment_status(a: PaymentIdArgs) -> dict:
    from app.dispatch import get_dispatcher
    with session_scope() as s:
        p = s.scalars(select(Payment).where(Payment.payment_id == a.payment_id)).first()
        if not p:
            return {"error": "payment not found"}
        if p.status != PaymentStatus.REQUIRES_RECONCILIATION:
            return {"error": f"payment is {p.status}; a status check applies only to REQUIRES_RECONCILIATION"}
    get_dispatcher().resolve(a.payment_id)
    with session_scope() as s:
        return {"payment_id": a.payment_id, "status": pay_svc.get_payment(s, a.payment_id).status, "note": "Provider status check dispatched."}


@tool("replay_webhook_delivery", "Re-send a failed webhook delivery (creates a new linked delivery; receivers de-duplicate on event id).",
      "webhooks:manage", DeliveryArgs, writes=True)
def replay_webhook_delivery(a: DeliveryArgs) -> dict:
    from app.dispatch import get_dispatcher
    rt = get_runtime()
    with session_scope() as s:
        orig = s.get(WebhookDelivery, a.delivery_id)
        if not orig or orig.status not in ("DEAD", "FAILED", "RETRY"):
            return {"error": "delivery not found or not eligible for replay"}
        new = webhooks.replay(s, a.delivery_id, rt.principal.email)
        nid = new.id
    get_dispatcher().deliver_webhooks()
    return {"new_delivery_id": nid, "replay_of": a.delivery_id}


# ───────────────────────── execution wrapper ─────────────────────────
def execute_tool(name: str, raw_args: dict | None) -> dict:
    """The single choke point every tool call passes through (LLM-initiated or deterministic)."""
    rt = get_runtime()
    t0 = time.perf_counter()
    spec = REGISTRY.get(name)
    entry = {"tool": name, "ok": False}
    try:
        if spec is None:
            entry["error"] = "unknown tool"
            return {"error": f"unknown tool '{str(name)[:40]}'"}
        if not can(rt.principal, spec.permission):
            entry["error"] = "permission denied"
            with session_scope() as s:
                record_audit(s, "AGENT_TOOL_DENIED", "agent_tool", name, {"permission": spec.permission}, actor=rt.principal.email, role=rt.principal.role)
            return {"error": f"permission denied: your role ({rt.principal.role}) lacks '{spec.permission}'"}
        try:
            args = spec.schema(**(raw_args or {}))
        except ValidationError as exc:
            entry["error"] = "invalid arguments"
            return {"error": "invalid arguments: " + "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:3])}
        entry["args"] = clean(args.model_dump())
        result = spec.fn(args)
        entry["ok"] = "error" not in result
        if spec.writes:
            with session_scope() as s:
                record_audit(s, "AGENT_TOOL_CALLED", "agent_tool", name, {"args": entry["args"], "ok": entry["ok"]}, actor=rt.principal.email, role=rt.principal.role)
        return clean(result)
    except Exception as exc:  # noqa: BLE001 - a tool failure is data for the agent, not a crash
        logger.exception("tool failed", extra={"tool": name})
        entry["error"] = type(exc).__name__
        return {"error": "tool failed internally"}
    finally:
        entry["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        rt.calls.append(entry)


def langchain_tools(names: list[str] | None = None):
    """LangChain StructuredTool wrappers for an LLM to call. They route through execute_tool, so all controls still apply."""
    from langchain_core.tools import StructuredTool
    from app.agents.safety import wrap_untrusted
    out = []
    for n, spec in REGISTRY.items():
        if names is not None and n not in names:
            continue

        def _run(_n=n, **kwargs) -> str:
            return wrap_untrusted(_n, execute_tool(_n, kwargs))
        out.append(StructuredTool.from_function(func=_run, name=n, description=spec.description, args_schema=spec.schema))
    return out
