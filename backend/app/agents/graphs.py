"""The seven agents, each a LangGraph StateGraph:  gather (deterministic tools) -> analyze (LLM or rules, validated) -> act (optional,
deterministic, permission-checked, request-only) -> finalize.  The refund agent adds a human-in-the-loop interrupt with a Postgres checkpoint."""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.agents.reasoning import BASE_ACTIONS, reason
from app.agents.tools import execute_tool, get_runtime
from app.config import get_settings
from app.db import session_scope
from app.models import ApprovalRequest, Refund
from sqlalchemy import select

logger = logging.getLogger("payshield.agents.graphs")


class AgentState(TypedDict, total=False):
    params: dict
    evidence: dict
    analysis: dict
    actions_taken: list
    result: dict
    # refund workflow
    verdict: dict
    refund_id: str
    approval_request_id: str
    approval_status: str
    waiting_message: str


def _tool(name: str, **args) -> dict:
    return execute_tool(name, args)


# ───────────────────────────── 1. Payment orchestration agent ─────────────────────────────
def _payment_rules(ev: dict) -> dict:
    p = ev["payment"]
    if "error" in p:
        return {"summary": "Payment not found.", "findings": [p["error"]], "recommended_actions": [{"action": "no_action", "params": {}, "reason": "unknown payment id"}]}
    st, fr, acts, finds = p["status"], p.get("failure_reason"), [], []
    finds.append(f"Status {st} after {p['attempt_count']} attempt(s); provider {p.get('provider_id') or 'not yet selected'}.")
    if st == "REQUIRES_RECONCILIATION":
        finds.append("The provider's outcome is unknown. The money may have moved, so the payment must not be charged again.")
        acts.append({"action": "check_status", "params": {"payment_id": p["payment_id"]}, "reason": "ask the provider for its record using the idempotency key"})
        summary = "Outcome unknown after a timeout or worker loss; a provider status check is the only safe next step."
    elif st == "PENDING":
        acts.append({"action": "wait", "params": {}, "reason": "an automatic retry is scheduled"})
        summary = f"A retry is scheduled{' for ' + str(p['next_retry_at']) if p.get('next_retry_at') else ''}; no action needed."
    elif st in ("PROCESSING", "VALIDATED", "CREATED"):
        acts.append({"action": "wait", "params": {}, "reason": "payment is moving through the pipeline"})
        summary = f"Payment is {st}; it should progress automatically."
    elif st == "FAILED":
        if fr and fr.get("retryable"):
            acts.append({"action": "manual_retry", "params": {"payment_id": p["payment_id"]}, "reason": f"{fr['code']} is a retryable failure"})
            summary = f"Failed with a retryable error ({fr['code']}); an operator may retry it."
        else:
            acts.append({"action": "no_action", "params": {}, "reason": "non-retryable decline"})
            summary = f"Failed with a final decline ({fr['code'] if fr else p.get('failure_code')}); retrying would not help."
        if fr:
            finds.append(f"Failure class {fr['category']}: {fr['description']}")
    elif st in ("SUCCEEDED", "PARTIALLY_REFUNDED", "REFUNDED", "REFUND_PENDING"):
        summary = f"Payment is complete ({st}); {p['refunded_paise']} paise refunded so far."
        acts.append({"action": "no_action", "params": {}, "reason": "nothing to do"})
    else:
        summary = f"Payment is {st}."
    if p.get("open_cases"):
        finds.append(f"{len(p['open_cases'])} open reconciliation case(s): " + ", ".join(c["type"] for c in p["open_cases"]))
    return {"summary": summary, "findings": finds, "recommended_actions": acts}


# ───────────────────────────── 2. Failure recovery agent ─────────────────────────────
INFRA = {"PROVIDER_UNAVAILABLE", "PROVIDER_TIMEOUT", "NETWORK_TIMEOUT", "RATE_LIMIT", "PROVIDER_STATUS_UNKNOWN"}


def _failure_rules(ev: dict) -> dict:
    f, provs = ev["failures"], ev["providers"]["providers"]
    total = sum(f["by_failure_code"].values())
    finds, acts = [], []
    if total == 0 and not f["payments"]:
        return {"summary": "No failures in the window.", "findings": [], "recommended_actions": [{"action": "no_action", "params": {}, "reason": "healthy"}]}
    for code, n in sorted(f["by_failure_code"].items(), key=lambda kv: -kv[1])[:4]:
        kind = "infrastructure" if code in INFRA else "customer/bank-side (final)"
        finds.append(f"{n} payment(s) failed with {code} ({kind}).")
    for prov, n in f["by_provider"].items():
        if total and n / total >= 0.6 and total >= 3:
            finds.append(f"Provider {prov} accounts for {n}/{total} failures.")
            acts.append({"action": "escalate_to_human", "params": {"provider_id": prov}, "reason": "failures concentrate on one provider; consider reviewing its health/circuit"})
    for p in provs:
        if p["circuit"] != "CLOSED":
            finds.append(f"Circuit for {p['provider_id']} is {p['circuit']}.")
    uncertain = [x for x in f["payments"] if x["status"] == "REQUIRES_RECONCILIATION"]
    for x in uncertain[:5]:
        acts.append({"action": "check_status", "params": {"payment_id": x["payment_id"]}, "reason": "uncertain outcome: query the provider"})
    retryable = [x for x in f["payments"] if x["status"] == "FAILED" and x.get("failure_code") in INFRA]
    if retryable:
        acts.append({"action": "manual_retry", "params": {"payment_id": retryable[0]["payment_id"]}, "reason": f"{len(retryable)} failed on infrastructure errors and may be retryable"})
    summary = f"{total} failed and {len(uncertain)} uncertain payment(s) in the last {f['window_hours']}h."
    return {"summary": summary, "findings": finds, "recommended_actions": acts or [{"action": "no_action", "params": {}, "reason": "failures look like final declines"}]}


# ───────────────────────────── 3. Provider routing agent ─────────────────────────────
def _routing_rules(ev: dict) -> dict:
    provs = {p["provider_id"]: p for p in ev["providers"]["providers"] if p["enabled"]}
    finds, acts = [], []
    for p in provs.values():
        rate = f"{p['success_rate']}%" if p["success_rate"] is not None else "no data"
        finds.append(f"{p['provider_id']}: circuit {p['circuit']}, success {rate}, avg latency {p['avg_latency_ms']} ms.")
    rec = {k: v.get("selected") for k, v in ev["recommendations"].items() if "selected" in v}
    finds.append("Routing engine picks: " + ", ".join(f"{k}→{v}" for k, v in rec.items()))
    rated = [p for p in provs.values() if p["success_rate"] is not None and p["attempts"] >= 10]
    target = None
    if len(rated) >= 2:
        best, worst = max(rated, key=lambda p: p["success_rate"]), min(rated, key=lambda p: p["success_rate"])
        if best["success_rate"] - worst["success_rate"] >= 5:
            target = "reliability"
            finds.append(f"{worst['provider_id']} trails {best['provider_id']} by {round(best['success_rate'] - worst['success_rate'], 1)} points.")
    if any(p["circuit"] != "CLOSED" for p in provs.values()):
        target = target or "adaptive"
    active = ev["policy"]["strategy"]
    if target and target != active:
        acts.append({"action": "propose_routing_change", "params": {"strategy": target}, "reason": f"current strategy is {active}; {target} reacts better to the observed spread"})
        summary = f"Recommend moving from {active} to {target}; a human approver must approve."
    else:
        acts.append({"action": "no_action", "params": {}, "reason": "current strategy fits observed behaviour"})
        summary = f"Current strategy ({active}) fits the observed provider behaviour."
    return {"summary": summary, "findings": finds, "recommended_actions": acts}


# ───────────────────────────── 4. Reconciliation agent ─────────────────────────────
AUTO_OK = {"UNCERTAIN_OUTCOME"}
MONEY = {"AMOUNT_MISMATCH", "DUPLICATE_RECORD", "MISSING_PROVIDER", "MISSING_INTERNAL", "SETTLEMENT_MISMATCH", "CURRENCY_MISMATCH", "UNCERTAIN_REFUND", "REFERENCE_MISMATCH"}


def _recon_rules(ev: dict) -> dict:
    cases = ev["cases"]["cases"]
    if not cases:
        return {"summary": "No open reconciliation cases.", "findings": [], "recommended_actions": [{"action": "no_action", "params": {}, "reason": "clean"}]}
    by: dict[str, int] = {}
    finds, acts = [], []
    for c in cases:
        by[c["type"]] = by.get(c["type"], 0) + 1
    finds += [f"{n} × {t}" for t, n in sorted(by.items(), key=lambda kv: -kv[1])]
    for c in cases[:15]:
        if c["type"] in AUTO_OK and c["payment_id"]:
            acts.append({"action": "check_status", "params": {"payment_id": c["payment_id"]}, "reason": f"{c['case_id']}: provider evidence can settle it"})
        elif c["type"] == "STATUS_MISMATCH":
            acts.append({"action": "open_runbook", "params": {"query": "reconciliation safe automatic resolution"}, "reason": f"{c['case_id']}: confirm provider state, then the next scheduled run resolves it if policy allows"})
        elif c["type"] in MONEY:
            acts.append({"action": "escalate_to_human", "params": {"case_id": c["case_id"]}, "reason": f"{c['type']} involves money: a person must resolve and record why"})
    return {"summary": f"{len(cases)} open case(s): {sum(v for t, v in by.items() if t in MONEY)} need a human, {sum(v for t, v in by.items() if t in AUTO_OK)} can be settled by a provider status check.",
            "findings": finds, "recommended_actions": acts[:8]}


# ───────────────────────────── 5. Webhook agent ─────────────────────────────
def _classify_webhook_error(f: dict) -> str:
    h, err = f.get("http_status"), (f.get("error") or "")
    if err.startswith("blocked"):
        return "unsafe URL (resolves to a private address)"
    if h and 400 <= h < 500:
        return f"receiver rejected the request (HTTP {h}); check the URL and signature verification"
    if h and h >= 500:
        return f"receiver server error (HTTP {h}); retry after it recovers"
    if "Timeout" in err or "Connect" in err:
        return "receiver unreachable or slow"
    return "unclassified failure"


def _webhook_rules(ev: dict) -> dict:
    w = ev["webhooks"]
    fails = w["recent_failures"]
    if not fails:
        return {"summary": "All webhook deliveries are healthy.", "findings": [f"Delivery counts: {w['counts']}"], "recommended_actions": [{"action": "no_action", "params": {}, "reason": "healthy"}]}
    causes: dict[str, int] = {}
    for f in fails:
        c = _classify_webhook_error(f)
        causes[c] = causes.get(c, 0) + 1
    finds = [f"{n} delivery(ies): {c}" for c, n in causes.items()]
    acts = [{"action": "replay_webhook", "params": {"delivery_id": f["delivery_id"]}, "reason": "dead delivery; replay once the receiver is healthy"} for f in fails if f["status"] == "DEAD"][:5]
    acts.append({"action": "open_runbook", "params": {"query": "webhook failures retry dead letter"}, "reason": "receiver-side checklist"})
    return {"summary": f"{len(fails)} recent failing delivery(ies); most likely cause: {max(causes, key=causes.get)}.", "findings": finds, "recommended_actions": acts}


# ───────────────────────────── 6. Monitoring / incident agent ─────────────────────────────
def severity(h: dict) -> str:
    if h["open_circuits"] >= 2 or (h["open_circuits"] >= 1 and h["success_rate"] < 80) or h["unresolved_dead_letters"] >= 10:
        return "CRITICAL"
    if (h["open_circuits"] or h["unresolved_dead_letters"] or h["outbox_backlog"] > 100 or h["stale_payments"] or h["open_reconciliation_cases"]
            or h["requires_reconciliation_payments"] or h["webhook_backlog"] > 100):
        return "WARNING"
    return "INFO"


def _monitor_rules(ev: dict) -> dict:
    h = ev["health"]
    sev = severity(h)
    finds, acts = [], []
    if h["open_circuits"]:
        finds.append(f"Open circuit(s): {', '.join(h['open_circuit_providers'])}.")
        acts.append({"action": "open_runbook", "params": {"query": "circuit breaker open"}, "reason": "traffic is failing over; confirm the provider recovers"})
    if h["unresolved_dead_letters"]:
        finds.append(f"{h['unresolved_dead_letters']} unresolved dead-letter item(s): automatic recovery gave up on these.")
        acts.append({"action": "escalate_to_human", "params": {}, "reason": "review the dead-letter queue"})
    if h["outbox_backlog"] > 100:
        finds.append(f"Outbox backlog {h['outbox_backlog']}: the relay may be stopped.")
    if h["stale_payments"]:
        finds.append(f"{h['stale_payments']} payment(s) stuck in PROCESSING/REQUIRES_RECONCILIATION for over 10 minutes.")
        acts.append({"action": "open_runbook", "params": {"query": "timeouts are not failures"}, "reason": "uncertain-outcome procedure"})
    if h["open_reconciliation_cases"]:
        finds.append(f"{h['open_reconciliation_cases']} open reconciliation case(s).")
    if h["pending_approvals"]:
        finds.append(f"{h['pending_approvals']} approval(s) waiting for a human.")
    return {"summary": f"{sev}: " + ("system is healthy." if sev == "INFO" else f"{len(finds)} issue(s) need attention."),
            "findings": finds, "recommended_actions": acts or [{"action": "no_action", "params": {}, "reason": "healthy"}], "severity": sev}


# ───────────────────────────── graph assembly ─────────────────────────────
def _build_simple(name: str, role: str, gather: Callable[[dict], dict], rules: Callable[[dict], dict], extra_actions: set[str],
                  act: Callable[[dict, dict], list] | None = None):
    def n_gather(s: AgentState) -> AgentState:
        return {"evidence": gather(s.get("params", {}))}

    def n_analyze(s: AgentState) -> AgentState:
        return {"analysis": reason(name, role, s["evidence"], BASE_ACTIONS | extra_actions, rules)}

    def n_act(s: AgentState) -> AgentState:
        return {"actions_taken": act(s["params"], s["analysis"]) if act else []}

    def n_final(s: AgentState) -> AgentState:
        a = s["analysis"]
        extra = {"severity": a.get("severity")} if a.get("severity") else {}
        return {"result": {"agent": name, "mode": a["mode"], "summary": a["summary"], "findings": a["findings"],
                           "recommended_actions": a["recommended_actions"], "confidence": a.get("confidence"),
                           "actions_taken": s.get("actions_taken", []), **extra}}

    g = StateGraph(AgentState)
    for n, f in (("gather", n_gather), ("analyze", n_analyze), ("act", n_act), ("finalize", n_final)):
        g.add_node(n, f)
    g.add_edge(START, "gather"); g.add_edge("gather", "analyze"); g.add_edge("analyze", "act"); g.add_edge("act", "finalize"); g.add_edge("finalize", END)
    return g.compile()


def _g_payment(p): return {"payment": _tool("get_payment", payment_id=p["payment_id"])}
def _g_failures(p): return {"failures": _tool("list_recent_failures", hours=int(p.get("hours", 24)), limit=30), "providers": _tool("get_provider_status")}
def _g_routing(p):
    recs = {s: _tool("get_routing_recommendation", strategy=s) for s in ("reliability", "speed", "cost", "balanced")}
    from app.models import RoutingPolicy
    with session_scope() as s:
        pol = s.scalars(select(RoutingPolicy).where(RoutingPolicy.active.is_(True))).first()
        policy = {"strategy": pol.strategy if pol else "balanced", "weights": pol.weights if pol else {}}
    return {"providers": _tool("get_provider_status"), "recommendations": recs, "policy": policy}
def _g_recon(p): return {"cases": _tool("list_reconciliation_cases"), "health": _tool("get_system_health")}
def _g_webhook(p): return {"webhooks": _tool("get_webhook_health")}
def _g_monitor(p): return {"health": _tool("get_system_health"), "providers": _tool("get_provider_status"), "webhooks": _tool("get_webhook_health")}


def _act_routing(params, analysis) -> list:
    out = []
    if params.get("propose"):
        for a in analysis["recommended_actions"]:
            if a["action"] == "propose_routing_change" and a["params"].get("strategy"):
                r = _tool("propose_routing_policy", strategy=a["params"]["strategy"], reason="proposed by routing agent: " + a["reason"][:200])
                out.append({"tool": "propose_routing_policy", "result": r})
                a["executed"] = "error" not in r
    return out


def _act_recon(params, analysis) -> list:
    out = []
    if params.get("auto_check"):
        for a in analysis["recommended_actions"]:
            if a["action"] == "check_status" and a["params"].get("payment_id"):
                r = _tool("check_unknown_payment_status", payment_id=a["params"]["payment_id"])
                out.append({"tool": "check_unknown_payment_status", "result": r})
                a["executed"] = "error" not in r
    return out


def _act_webhook(params, analysis) -> list:
    out = []
    if params.get("replay"):
        for a in analysis["recommended_actions"]:
            if a["action"] == "replay_webhook" and a["params"].get("delivery_id"):
                r = _tool("replay_webhook_delivery", delivery_id=int(a["params"]["delivery_id"]))
                out.append({"tool": "replay_webhook_delivery", "result": r})
                a["executed"] = "error" not in r
    return out


# ───────────────────────────── 7. Refund agent with human-in-the-loop ─────────────────────────────
def _refund_gather(s: AgentState) -> AgentState:
    p = s["params"]
    pay = _tool("get_payment", payment_id=p["payment_id"])
    return {"evidence": {"payment": pay, "policy": _tool("search_knowledge_base", query="refund policy approval partial multiple")}}


def _refund_rules(ev: dict) -> dict:
    pay = ev["payment"]
    if "error" in pay:
        return {"summary": "Payment not found.", "findings": [pay["error"]], "recommended_actions": [], "eligible": False}
    refunded_or_reserved = pay["refunded_paise"] + sum(r["amount_paise"] for r in pay["refunds"] if r["status"] in ("PENDING_APPROVAL", "APPROVED", "EXECUTING", "UNKNOWN"))
    remaining = pay["amount_paise"] - refunded_or_reserved
    ok = pay["status"] in ("SUCCEEDED", "PARTIALLY_REFUNDED", "REFUND_PENDING") and remaining > 0
    finds = [f"Payment is {pay['status']}; {pay['amount_paise']} paid, {refunded_or_reserved} refunded or reserved, {remaining} refundable."]
    if pay.get("open_cases"):
        finds.append("There is an open reconciliation case on this payment; a human should look before money moves.")
    return {"summary": "Eligible for a refund request." if ok else "Not eligible for a refund.", "findings": finds, "eligible": ok, "max_refundable_paise": max(remaining, 0),
            "recommended_actions": [{"action": "request_refund", "params": {"payment_id": pay["payment_id"]}, "reason": "creates a request; a human must approve"}] if ok else []}


def _refund_analyze(s: AgentState) -> AgentState:
    ev, params = s["evidence"], s["params"]
    analysis = reason("refund", "Assess whether a refund REQUEST is reasonable. You cannot approve or execute refunds.", ev, BASE_ACTIONS | {"request_refund"}, _refund_rules)
    rules = _refund_rules(ev)                                       # eligibility is ALWAYS decided by deterministic rules, never by the model
    amount = int(params.get("amount_paise") or rules.get("max_refundable_paise", 0))
    eligible = bool(rules["eligible"]) and 0 < amount <= rules.get("max_refundable_paise", 0)
    note = "" if eligible else f" Requested {amount} paise exceeds what can be refunded ({rules.get('max_refundable_paise', 0)})." if rules["eligible"] else ""
    return {"analysis": analysis, "verdict": {"eligible": eligible, "amount_paise": amount, "max_refundable_paise": rules.get("max_refundable_paise", 0), "note": note.strip()}}


def _refund_route(s: AgentState) -> str:
    return "request_approval" if s["verdict"]["eligible"] else "finalize"


def _refund_request(s: AgentState) -> AgentState:
    p, v = s["params"], s["verdict"]
    r = _tool("request_refund", payment_id=p["payment_id"], amount_paise=v["amount_paise"], reason=str(p.get("reason", "requested via refund agent"))[:300])
    if "error" in r:
        return {"verdict": {**v, "eligible": False, "note": r["error"]}, "actions_taken": [{"tool": "request_refund", "result": r}]}
    return {"refund_id": r["refund_id"], "approval_request_id": r["approval_request_id"], "approval_status": "PENDING",
            "actions_taken": [{"tool": "request_refund", "result": r}]}


def _after_request(s: AgentState) -> str:
    return "await_approval" if s.get("refund_id") else "finalize"


def _approval_state(approval_request_id: str) -> str:
    with session_scope() as sess:
        ap = sess.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == approval_request_id)).first()
        return ap.status if ap else "MISSING"


def _await_approval(s: AgentState) -> AgentState:
    """Pause the graph until a HUMAN decides. The decision is read from the database on every resume; whatever value the caller
    passes to resume() is ignored, so a forged 'approved' cannot advance the workflow."""
    status = _approval_state(s["approval_request_id"])
    if status == "PENDING":
        interrupt({"type": "approval_required", "approval_request_id": s["approval_request_id"], "refund_id": s["refund_id"],
                   "message": "A human approver must approve or reject this refund request."})
        status = _approval_state(s["approval_request_id"])          # re-read after resume
    return {"approval_status": status}


def _after_wait(s: AgentState) -> str:
    return "await_approval" if s["approval_status"] == "PENDING" else "finalize"


def _refund_finalize(s: AgentState) -> AgentState:
    v, a = s["verdict"], s["analysis"]
    out = {"agent": "refund", "mode": a["mode"], "findings": a["findings"], "confidence": a.get("confidence"), "actions_taken": s.get("actions_taken", []),
           "recommended_actions": a["recommended_actions"], "eligible": v["eligible"]}
    if not v["eligible"]:
        out |= {"workflow_status": "NOT_ELIGIBLE", "summary": "No refund request was created. " + (v.get("note") or a["summary"])}
    else:
        with session_scope() as sess:
            r = sess.scalars(select(Refund).where(Refund.refund_id == s["refund_id"])).first()
            rstatus = r.status if r else "MISSING"
        out |= {"refund_id": s["refund_id"], "approval_request_id": s["approval_request_id"], "approval_status": s["approval_status"], "refund_status": rstatus,
                "workflow_status": {"APPROVED": "APPROVED", "REJECTED": "REJECTED", "EXPIRED": "EXPIRED"}.get(s["approval_status"], "WAITING_FOR_APPROVAL"),
                "summary": f"Refund {s['refund_id']} is {rstatus} (approval {s['approval_status']})."}
    return {"result": out}


def _build_refund(checkpointer):
    g = StateGraph(AgentState)
    g.add_node("gather", _refund_gather); g.add_node("analyze", _refund_analyze); g.add_node("request_approval", _refund_request)
    g.add_node("await_approval", _await_approval); g.add_node("finalize", _refund_finalize)
    g.add_edge(START, "gather"); g.add_edge("gather", "analyze")
    g.add_conditional_edges("analyze", _refund_route, {"request_approval": "request_approval", "finalize": "finalize"})
    g.add_conditional_edges("request_approval", _after_request, {"await_approval": "await_approval", "finalize": "finalize"})
    g.add_conditional_edges("await_approval", _after_wait, {"await_approval": "await_approval", "finalize": "finalize"})
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)


# ───────────────────────────── checkpointer & registry ─────────────────────────────
_lock = threading.Lock()
_pool = None
_saver = None


def get_checkpointer():
    """LangGraph PostgresSaver on a small connection pool. State survives process restarts because it lives in PostgreSQL."""
    global _pool, _saver
    with _lock:
        if _saver is None:
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            url = get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
            _pool = ConnectionPool(url, max_size=4, kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}, open=True)
            saver = PostgresSaver(_pool)
            saver.setup()
            _saver = saver
        return _saver


def reset_checkpointer() -> None:
    global _pool, _saver
    with _lock:
        if _pool is not None:
            _pool.close()
        _pool, _saver = None, None


SIMPLE_AGENTS = {
    "payment_orchestration": dict(role="Explain a payment's journey and say what safe next step, if any, exists.", gather=_g_payment, rules=_payment_rules, extra={"manual_retry"}),
    "failure_recovery": dict(role="Analyse recent failures, separate infrastructure faults from final declines, recommend recovery steps.", gather=_g_failures, rules=_failure_rules, extra={"manual_retry"}),
    "provider_routing": dict(role="Assess provider health and recommend the routing strategy; changes need human approval.", gather=_g_routing, rules=_routing_rules, extra={"propose_routing_change"}, act=_act_routing),
    "reconciliation": dict(role="Triage reconciliation cases: what a provider status check can settle versus what a person must resolve.", gather=_g_recon, rules=_recon_rules, extra=set(), act=_act_recon),
    "webhook": dict(role="Diagnose failing webhook deliveries and recommend replays.", gather=_g_webhook, rules=_webhook_rules, extra={"replay_webhook"}, act=_act_webhook),
    "monitoring": dict(role="Summarise operational health as an incident report with a severity.", gather=_g_monitor, rules=_monitor_rules, extra=set()),
}
AGENT_NAMES = [*SIMPLE_AGENTS, "refund"]
_compiled: dict[str, Any] = {}


def get_graph(name: str):
    if name == "refund":
        return _build_refund(get_checkpointer())               # cheap to rebuild; the checkpointer is the shared state
    if name not in SIMPLE_AGENTS:
        raise KeyError(name)
    if name not in _compiled:
        c = SIMPLE_AGENTS[name]
        _compiled[name] = _build_simple(name, c["role"], c["gather"], c["rules"], c["extra"], c.get("act"))
    return _compiled[name]
