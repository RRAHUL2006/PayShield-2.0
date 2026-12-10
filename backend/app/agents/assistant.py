"""The Claude operations assistant: answers questions using ONLY the controlled tools. With no LLM configured it answers from the
same tools with deterministic rules, so the feature works (and is testable) offline."""
from __future__ import annotations

import re
import time
import uuid

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from app.agents import graphs
from app.agents.llm import get_chat_model, model_name
from app.agents.observability import trace_context
from app.agents.safety import SYSTEM_RULES, redact_pii, sanitize_text, wrap_untrusted
from app.agents.tools import REGISTRY, Runtime, execute_tool, langchain_tools, reset_runtime, set_runtime
from app.config import get_settings
from app.db import session_scope
from app.models import AgentExecution
from app.security import Principal, can
from app.services.audit import record_audit

PAY_ID = re.compile(r"\bPAY-[A-Z0-9]{6,}\b")
REF_ID = re.compile(r"\bREF-[A-Z0-9]{6,}\b")
CAPABILITY = ("I can look up a payment or refund by id, summarise recent failures, check provider health and routing, triage reconciliation cases, "
              "inspect webhook delivery, report system health, and search the runbooks. I can also create refund or routing REQUESTS, but only a human can approve them.")

ASSISTANT_PROMPT = SYSTEM_RULES + """

You answer questions for payment operators. Use the tools to get facts; do not guess. Prefer one or two focused tool calls.
When asked to refund or change configuration, use the request tools; say clearly that a human approver must still approve.
When you used a runbook, cite its source file name."""


def _sanitize_keep_ids(question: str) -> str:
    """Sanitise free text but keep PAY-/REF- identifiers intact (the PII redactor would otherwise mask their digit runs)."""
    ids: list[str] = []

    def stash(m):
        ids.append(m.group(0))
        return f"IDTOKEN{len(ids) - 1}X"
    out = sanitize_text(re.sub(r"\b(?:PAY|REF)-[A-Za-z0-9]{6,}\b", stash, str(question)[:1600]), limit=800)
    return re.sub(r"IDTOKEN(\d+)X", lambda m: ids[int(m.group(1))] if int(m.group(1)) < len(ids) else "", out)


def _text(content) -> str:
    if isinstance(content, list):
        return " ".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return str(content)


def _offline(question: str) -> tuple[str, list[dict]]:
    q = question.lower()
    sources: list[dict] = []
    if m := PAY_ID.search(question.upper()):
        ev = {"payment": execute_tool("get_payment", {"payment_id": m.group(0)})}
        if "error" in ev["payment"]:
            return f"I could not find payment {m.group(0)}.", sources
        a = graphs._payment_rules(ev)
        return a["summary"] + " " + " ".join(a["findings"]), sources
    if m := REF_ID.search(question.upper()):
        r = execute_tool("get_refund_status", {"refund_id": m.group(0)})
        if "error" in r:
            return f"I could not find refund {m.group(0)}.", sources
        ap = r.get("approval") or {}
        return f"Refund {r['refund_id']} is {r['status']} for {r['amount_paise']} paise (approval {ap.get('status', 'n/a')}).", sources
    if re.search(r"what should|how (do|can|to|does)|runbook|procedure|policy|time ?out|why ", q):
        kb = execute_tool("search_knowledge_base", {"query": question[:300]})
        hits = kb.get("results", [])[:2]
        if hits:
            return " ".join(f"{h['section']}: {h['excerpt'][:350]}" for h in hits), [{"source": h["source"], "section": h["section"]} for h in hits]
    if "fail" in q:
        ev = {"failures": execute_tool("list_recent_failures", {}), "providers": execute_tool("get_provider_status", {})}
        a = graphs._failure_rules(ev)
        return a["summary"] + " " + " ".join(a["findings"][:4]), sources
    if re.search(r"provider|routing|circuit|latency", q):
        ev = {"providers": execute_tool("get_provider_status", {}), "recommendations": {s: execute_tool("get_routing_recommendation", {"strategy": s}) for s in ("reliability", "speed", "cost", "balanced")},
              "policy": {"strategy": "balanced"}}
        from app.models import RoutingPolicy
        from sqlalchemy import select
        with session_scope() as s:
            pol = s.scalars(select(RoutingPolicy).where(RoutingPolicy.active.is_(True))).first()
            ev["policy"] = {"strategy": pol.strategy if pol else "balanced"}
        a = graphs._routing_rules(ev)
        return " ".join(a["findings"][:5]), sources
    if re.search(r"reconcil|mismatch|case", q):
        ev = {"cases": execute_tool("list_reconciliation_cases", {})}
        a = graphs._recon_rules(ev)
        return a["summary"] + " " + " ".join(a["findings"][:4]), sources
    if "webhook" in q:
        a = graphs._webhook_rules({"webhooks": execute_tool("get_webhook_health", {})})
        return a["summary"] + " " + " ".join(a["findings"][:3]), sources
    if re.search(r"health|status|incident|dlq|dead|backlog|how is|approval", q):
        a = graphs._monitor_rules({"health": execute_tool("get_system_health", {})})
        return a["summary"] + " " + " ".join(a["findings"][:5]), sources
    kb = execute_tool("search_knowledge_base", {"query": question[:300]})
    hits = kb.get("results", [])[:2]
    if hits:
        sources = [{"source": h["source"], "section": h["section"]} for h in hits]
        return " ".join(f"{h['section']}: {h['excerpt'][:350]}" for h in hits), sources
    return CAPABILITY, sources


def _llm_loop(model, question: str, rt: Runtime) -> str:
    tools = langchain_tools()
    bound = model.bind_tools(tools)
    messages = [SystemMessage(content=ASSISTANT_PROMPT), HumanMessage(content=question)]
    for _ in range(get_settings().agent_max_iterations):
        resp = bound.invoke(messages)
        messages.append(resp)
        calls = getattr(resp, "tool_calls", None) or []
        if not calls:
            return _text(resp.content)
        for c in calls[:4]:
            result = execute_tool(c["name"], c.get("args") or {})            # the choke point: unknown tool / no permission / bad args all land here
            messages.append(ToolMessage(content=wrap_untrusted(c["name"], result), tool_call_id=c["id"]))
    return "I reached my step limit before finishing. Here is what I found so far; please narrow the question."


def ask(question: str, principal: Principal) -> dict:
    if not can(principal, "agents:use"):
        raise PermissionError("your role may not use the assistant")
    question = _sanitize_keep_ids(question)                   # the question is also untrusted input (pasted tickets, emails ...)
    rt = Runtime(principal)
    token = set_runtime(rt)
    started = time.perf_counter()
    mode, sources, error = "fallback", [], None
    try:
        model = get_chat_model()
        with trace_context("ops_assistant", uuid.uuid4().hex[:8], principal.email):
            if model is not None:
                try:
                    answer, mode = _llm_loop(model, question, rt), "llm"
                except Exception as exc:  # noqa: BLE001
                    error = type(exc).__name__
                    answer, sources = _offline(question)
            else:
                answer, sources = _offline(question)
        answer = redact_pii(answer)[:3000]
        created = [c for c in rt.calls if c["tool"] in REGISTRY and REGISTRY[c["tool"]].writes and c["ok"]]
        if created:
            answer += "\n\nRequests created (a human must still approve): " + ", ".join(c["tool"] for c in created)
        with session_scope() as s:
            s.add(AgentExecution(execution_id="EXE-" + uuid.uuid4().hex[:12].upper(), agent_name="ops_assistant", status="COMPLETED" if not error else "COMPLETED",
                                 mode=mode, input_summary=redact_pii(question)[:500], output_summary=answer[:900], tool_calls=rt.calls[:40],
                                 model=model_name() if mode == "llm" else None, duration_ms=round((time.perf_counter() - started) * 1000, 1),
                                 error=error, actor=principal.email))
            record_audit(s, "ASSISTANT_ASKED", "agent", "ops_assistant", {"tools": [c["tool"] for c in rt.calls][:20], "mode": mode}, actor=principal.email, role=principal.role)
        return {"answer": answer, "mode": mode, "sources": sources, "tool_calls": [{"tool": c["tool"], "ok": c["ok"]} for c in rt.calls],
                "requests_created": [c["tool"] for c in created]}
    finally:
        reset_runtime(token)
