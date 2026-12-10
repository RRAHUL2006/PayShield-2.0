"""Runs agents: sets the acting principal, traces (redacted), records every execution, tracks LangGraph workflow threads."""
from __future__ import annotations

import json
import time
import uuid

from langgraph.types import Command
from sqlalchemy import select

from app.agents import graphs
from app.agents.llm import model_name
from app.agents.observability import redact_payload, trace_context
from app.agents.safety import redact_pii, valid_id
from app.agents.tools import Runtime, reset_runtime, set_runtime
from app.db import session_scope
from app.models import AgentExecution, AgentWorkflow
from app.security import Principal, can
from app.services import events
from app.services.audit import record_audit


class AgentError(Exception):
    pass


class AgentForbidden(AgentError):
    pass


class AgentNotFound(AgentError):
    pass


def _validate(name: str, params: dict) -> dict:
    if name not in graphs.AGENT_NAMES:
        raise AgentNotFound(f"unknown agent '{name[:40]}'")
    p = dict(params or {})
    if name in ("payment_orchestration", "refund"):
        if not valid_id(str(p.get("payment_id", ""))):
            raise AgentError("payment_id is required and must be a valid identifier")
    if name == "refund":
        amt = p.get("amount_paise")
        if amt is not None and (not isinstance(amt, int) or isinstance(amt, bool) or amt <= 0):
            raise AgentError("amount_paise must be a positive integer")
        p["reason"] = str(p.get("reason", "requested via refund agent"))[:300]
    if name == "failure_recovery":
        p["hours"] = max(1, min(int(p.get("hours", 24)), 720))
    for flag in ("propose", "auto_check", "replay"):
        if flag in p:
            p[flag] = bool(p[flag])
    return p


def _record(session, name, thread_id, status, result, rt, started, principal, params, model, error=None):
    usage = {}
    session.add(AgentExecution(
        execution_id="EXE-" + uuid.uuid4().hex[:12].upper(), agent_name=name, thread_id=thread_id, status=status,
        mode=(result or {}).get("mode", "fallback"), input_summary=redact_pii(json.dumps(redact_payload(params), default=str))[:500],
        output_summary=redact_pii((result or {}).get("summary", ""))[:900], tool_calls=rt.calls[:40], model=model if (result or {}).get("mode") == "llm" else None,
        duration_ms=round((time.perf_counter() - started) * 1000, 1), error=error, actor=principal.email,
        input_tokens=usage.get("input"), output_tokens=usage.get("output")))
    record_audit(session, "AGENT_RUN", "agent", name, {"status": status, "tools": [c["tool"] for c in rt.calls][:20], "mode": (result or {}).get("mode")},
                 actor=principal.email, role=principal.role)


def run_agent(name: str, params: dict | None, principal: Principal) -> dict:
    if not can(principal, "agents:use"):
        raise AgentForbidden("your role may not use agents")
    p = _validate(name, params or {})
    rt = Runtime(principal)
    token = set_runtime(rt)
    started = time.perf_counter()
    thread_id = f"refund-{uuid.uuid4().hex[:16]}" if name == "refund" else None
    exec_id = uuid.uuid4().hex[:8]
    try:
        with trace_context(name, exec_id, principal.email):
            graph = graphs.get_graph(name)
            cfg = {"configurable": {"thread_id": thread_id}} if thread_id else None
            out = graph.invoke({"params": p, "actions_taken": []}, cfg) if cfg else graph.invoke({"params": p, "actions_taken": []})
            if thread_id:
                snap = graph.get_state(cfg)
                if snap.next:                                           # paused at the human gate
                    v = snap.values
                    result = {"agent": "refund", "workflow_status": "WAITING_FOR_APPROVAL", "thread_id": thread_id, "refund_id": v.get("refund_id"),
                              "approval_request_id": v.get("approval_request_id"), "mode": v["analysis"]["mode"], "findings": v["analysis"]["findings"],
                              "summary": f"Refund request {v.get('refund_id')} created and waiting for a human approver. No money has moved.",
                              "actions_taken": v.get("actions_taken", []), "recommended_actions": v["analysis"]["recommended_actions"]}
                    status = "INTERRUPTED"
                else:
                    result, status = snap.values["result"], "COMPLETED"
            else:
                result, status = out["result"], "COMPLETED"
        with session_scope() as s:
            if thread_id:
                s.add(AgentWorkflow(thread_id=thread_id, workflow_type="refund", entity_id=p["payment_id"],
                                    status="INTERRUPTED" if status == "INTERRUPTED" else "COMPLETED", last_node="await_approval" if status == "INTERRUPTED" else "finalize"))
                result["thread_id"] = thread_id
            _record(s, name, thread_id, status, result, rt, started, principal, p, model_name())
        return result
    except AgentError:
        raise
    except Exception as exc:  # noqa: BLE001
        with session_scope() as s:
            _record(s, name, thread_id, "FAILED", None, rt, started, principal, p, model_name(), error=type(exc).__name__ + ": " + str(exc)[:300])
        raise AgentError("the agent run failed; see the execution log") from exc
    finally:
        reset_runtime(token)


def resume_refund(thread_id: str, principal: Principal) -> dict:
    """Wake a paused refund workflow. The caller supplies NO decision: the graph re-reads the human's decision from the database."""
    if not can(principal, "agents:use"):
        raise AgentForbidden("your role may not use agents")
    with session_scope() as s:
        wf = s.get(AgentWorkflow, thread_id)
        if wf is None:
            raise AgentNotFound("workflow not found")
        if wf.status != "INTERRUPTED":
            raise AgentError(f"workflow is {wf.status}, not waiting for approval")
    rt = Runtime(principal)
    token = set_runtime(rt)
    started = time.perf_counter()
    try:
        graph = graphs.get_graph("refund")
        cfg = {"configurable": {"thread_id": thread_id}}
        graph.invoke(Command(resume=True), cfg)
        snap = graph.get_state(cfg)
        if snap.next:
            v = snap.values
            result = {"agent": "refund", "workflow_status": "WAITING_FOR_APPROVAL", "thread_id": thread_id, "refund_id": v.get("refund_id"),
                      "approval_request_id": v.get("approval_request_id"), "mode": v["analysis"]["mode"], "summary": "Still waiting for a human decision.",
                      "findings": v["analysis"]["findings"], "actions_taken": v.get("actions_taken", []), "recommended_actions": []}
            status = "INTERRUPTED"
        else:
            result, status = snap.values["result"], "COMPLETED"
        with session_scope() as s:
            wf = s.get(AgentWorkflow, thread_id)
            wf.status, wf.last_node, wf.resumed_count, wf.updated_at = status, "await_approval" if status == "INTERRUPTED" else "finalize", wf.resumed_count + 1, events.utcnow()
            _record(s, "refund", thread_id, status, result, rt, started, principal, {"resume": thread_id}, model_name())
        result["thread_id"] = thread_id
        return result
    finally:
        reset_runtime(token)


def list_executions(limit: int = 50) -> list[dict]:
    from app.api.common import row
    with session_scope() as s:
        return [row(e) for e in s.scalars(select(AgentExecution).order_by(AgentExecution.id.desc()).limit(limit))]
