import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { Badge, Button, Card, ErrorBox, Field, inputClass, Json, Loadable, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, formatMs, rupeesToPaise, type Row } from "../lib/format";

const DESCRIPTIONS: Record<string, string> = {
  payment_orchestration: "Explains one payment's journey and the next safe step.",
  failure_recovery: "Separates infrastructure faults from final declines.",
  provider_routing: "Assesses providers; can PROPOSE a routing change (needs approval).",
  reconciliation: "Triages cases: what a status check can settle vs. what a person must resolve.",
  webhook: "Diagnoses failing deliveries.",
  monitoring: "Incident summary with a severity.",
  refund: "Creates a refund REQUEST, then pauses until a human decides.",
};

export default function Agents() {
  const info = useApi<Row>("/agents");
  const execs = useApi<Row[]>("/agents/executions", { limit: 30 }, 10000);
  const flows = useApi<Row[]>("/agents/workflows", undefined, 10000);
  const act = useAction();
  const [name, setName] = useState("monitoring");
  const [paymentId, setPaymentId] = useState("");
  const [amount, setAmount] = useState("");
  const [flag, setFlag] = useState(false);
  const [result, setResult] = useState<Row | null>(null);
  const needsPayment = name === "payment_orchestration" || name === "refund";

  async function run() {
    const params: Row = {};
    if (needsPayment) params.payment_id = paymentId.trim();
    if (name === "refund" && amount) { const p = rupeesToPaise(amount); if (p === null) return; params.amount_paise = p; }
    if (name === "provider_routing" && flag) params.propose = true;
    if (name === "reconciliation" && flag) params.auto_check = true;
    if (name === "webhook" && flag) params.replay = true;
    const r = await act.exec(() => api<Row>(`/agents/${name}/run`, { body: { params } }));
    if (r) { setResult(r); execs.reload(); flows.reload(); }
  }
  return (
    <>
      <PageHeader title="AI Agents" subtitle="Seven LangGraph agents gather facts with controlled tools, analyse them (Claude when configured, deterministic rules otherwise) and return advice. They cannot approve, execute or settle anything." />
      <Loadable loading={info.loading} error={info.error} data={info.data}>
        {info.data && <div className="mb-4 flex flex-wrap items-center gap-2 text-sm"><Badge tone={info.data.llm_configured ? "good" : "warn"}>{info.data.llm_configured ? "Claude connected" : "Fallback mode (rules)"}</Badge><span className="text-slate-600">{info.data.guarantee}</span></div>}
      </Loadable>
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Run an agent">
          <ErrorBox message={act.error} />
          <Field label="Agent" hint={DESCRIPTIONS[name]}><select className={inputClass} value={name} onChange={(e) => { setName(e.target.value); setFlag(false); }}>{Object.keys(DESCRIPTIONS).map((n) => <option key={n}>{n}</option>)}</select></Field>
          {needsPayment && <Field label="Payment id"><input className={inputClass} value={paymentId} onChange={(e) => setPaymentId(e.target.value)} placeholder="PAY-…" /></Field>}
          {name === "refund" && <Field label="Refund amount (₹)" hint="Leave empty for the full refundable amount."><input className={inputClass} value={amount} onChange={(e) => setAmount(e.target.value)} /></Field>}
          {["provider_routing", "reconciliation", "webhook"].includes(name) && <label className="mb-3 flex items-center gap-2 text-sm"><input type="checkbox" checked={flag} onChange={(e) => setFlag(e.target.checked)} />{name === "provider_routing" ? "Create the routing proposal (still needs approval)" : name === "reconciliation" ? "Run provider status checks for uncertain payments" : "Replay dead deliveries"}</label>}
          <Button variant="primary" disabled={act.busy || (needsPayment && !paymentId.trim())} onClick={run}>{act.busy ? "Running…" : "Run agent"}</Button>
        </Card>
        <Card title="Result">
          {!result ? <p className="text-sm text-slate-500">Run an agent to see its analysis.</p> : (
            <div className="space-y-2 text-sm">
              <div className="flex items-center gap-2"><b>{result.agent}</b><Badge>{result.mode}</Badge>{result.workflow_status && <StatusBadge status={result.workflow_status} />}{result.severity && <StatusBadge status={result.severity} />}</div>
              <p>{result.summary}</p>
              {result.findings?.length > 0 && <ul className="list-disc pl-5">{result.findings.map((f: string, i: number) => <li key={i}>{f}</li>)}</ul>}
              {result.recommended_actions?.length > 0 && <div><div className="text-xs font-semibold uppercase text-slate-500">Recommendations</div><ul className="list-disc pl-5">{result.recommended_actions.map((a: Row, i: number) => <li key={i}><b>{a.action}</b> — {a.reason} {a.requires_human && <Badge tone="warn">needs a human</Badge>}</li>)}</ul></div>}
              {result.approval_request_id && <p className="rounded-lg bg-amber-50 p-2 text-amber-900">Approval <b>{result.approval_request_id}</b> is waiting on the Approvals page. No money has moved.</p>}
              <Json value={result} />
            </div>)}
        </Card>
      </div>
      <Card title="Refund workflows (paused at the human gate)" className="mt-4">
        <Loadable loading={flows.loading} error={flows.error} data={flows.data}><Table rows={flows.data} empty="No workflows." columns={[
          { header: "Thread", cell: (r) => <span className="font-mono text-xs">{r.thread_id}</span> }, { header: "Payment", cell: (r) => <span className="font-mono text-xs">{r.entity_id}</span> }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
          { header: "Resumed", cell: (r) => r.resumed_count }, { header: "Updated", cell: (r) => formatDate(r.updated_at) },
          { header: "", cell: (r) => r.status === "INTERRUPTED" ? <Button onClick={async () => { const x = await act.exec(() => api<Row>(`/agents/refund/${r.thread_id}/resume`, { method: "POST" })); if (x) { setResult(x); flows.reload(); execs.reload(); } }}>Check & resume</Button> : null }]} /></Loadable>
        <p className="mt-2 text-xs text-slate-500">Resuming never carries a decision: the workflow re-reads the approver's decision from the database.</p>
      </Card>
      <Card title="Recent executions" className="mt-4">
        <Loadable loading={execs.loading} error={execs.error} data={execs.data}><Table rows={execs.data} empty="No executions yet." columns={[
          { header: "When", cell: (r) => formatDate(r.created_at) }, { header: "Agent", cell: (r) => r.agent_name }, { header: "Mode", cell: (r) => r.mode }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
          { header: "Summary", cell: (r) => <span className="text-xs">{r.output_summary}</span> }, { header: "Tools", cell: (r) => (r.tool_calls ?? []).length }, { header: "Time", cell: (r) => formatMs(r.duration_ms) }, { header: "By", cell: (r) => r.actor }]} /></Loadable>
      </Card>
    </>
  );
}
