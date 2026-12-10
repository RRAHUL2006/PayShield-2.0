import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, Field, inputClass, Json, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, formatMs, formatPaise, rupeesToPaise, type Row } from "../lib/format";

export default function PaymentDetail() {
  const { paymentId = "" } = useParams();
  const { can } = useAuth();
  const q = useApi<Row>(`/payments/${paymentId}`, undefined, 8000);
  const act = useAction();
  const [amount, setAmount] = useState("");
  const [reason, setReason] = useState("");
  const [explain, setExplain] = useState<Row | null>(null);
  const p = q.data;

  const refundable = p ? p.amount_paise - p.refunded_paise : 0;
  return (
    <>
      <PageHeader title={`Payment ${paymentId}`} subtitle={<Link className="text-indigo-600 hover:underline" to="/payments">← All payments</Link>} />
      <Loadable loading={q.loading} error={q.error} data={p}>
        {p && (
          <div className="space-y-4">
            <ErrorBox message={act.error} /><Notice message={act.notice} />
            <Card title="Summary" actions={<StatusBadge status={p.status} />}>
              <dl className="grid grid-cols-2 gap-x-6 gap-y-2 text-sm md:grid-cols-4">
                {[["Amount", formatPaise(p.amount_paise, p.currency)], ["Refunded", formatPaise(p.refunded_paise, p.currency)], ["Method", p.method], ["Provider", p.provider_name ?? p.provider_id ?? "—"],
                  ["Attempts", p.attempt_count], ["Routing", p.routing_strategy ?? "—"], ["Latency", formatMs(p.latency_ms)], ["Created", formatDate(p.created_at)],
                  ["Provider ref", p.provider_reference ?? "—"], ["Next retry", formatDate(p.next_retry_at)], ["Failure code", p.failure_code ?? "—"], ["Customer", p.customer_name]].map(([k, v]) => (
                  <div key={String(k)}><dt className="text-xs uppercase text-slate-500">{k}</dt><dd className="break-all">{v as string}</dd></div>))}
              </dl>
              {p.failure_reason && <p className="mt-3 rounded-lg bg-slate-50 p-2 text-sm text-slate-700"><b>{p.failure_reason.category}</b>: {p.failure_reason.description} {p.failure_reason.retryable ? "(retryable)" : "(final)"}</p>}
              {p.status === "REQUIRES_RECONCILIATION" && <p className="mt-3 rounded-lg bg-amber-50 p-2 text-sm text-amber-900">The provider's outcome is unknown. PayShield will ask the provider by idempotency key and will never charge again until it knows.</p>}
            </Card>
            <Card title="Actions">
              <div className="flex flex-wrap items-end gap-2">
                <Button onClick={async () => setExplain(await act.exec(() => api<Row>("/agents/payment_orchestration/run", { body: { params: { payment_id: paymentId } } })))}>Explain with agent</Button>
                {can("ADMIN", "OPERATOR") && p.status === "FAILED" && <Button onClick={async () => { await act.exec(() => api("/payments/" + paymentId + "/retry", { body: { reason: "manual retry from dashboard" } }), "Retry queued."); q.reload(); }}>Retry</Button>}
                {can("ADMIN", "OPERATOR") && ["SUCCEEDED", "PARTIALLY_REFUNDED"].includes(p.status) && (
                  <form className="flex flex-wrap items-end gap-2" onSubmit={async (e) => {
                    e.preventDefault();
                    const paise = amount ? rupeesToPaise(amount) : refundable;
                    if (paise === null || paise <= 0) return;
                    const r = await act.exec(() => api<Row>(`/payments/${paymentId}/refunds`, { body: { amount_paise: paise, reason: reason || undefined } }));
                    if (r) { act.exec(async () => r, `Refund ${r.refund_id} requested. A human approver must approve it before any money moves.`); setAmount(""); setReason(""); q.reload(); }
                  }}>
                    <Field label={`Refund ₹ (max ${formatPaise(refundable)})`}><input className={`${inputClass} !w-36`} value={amount} onChange={(e) => setAmount(e.target.value)} placeholder="full" /></Field>
                    <Field label="Reason"><input className={`${inputClass} !w-56`} value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
                    <Button type="submit" disabled={act.busy} className="mb-3">Request refund</Button>
                  </form>)}
              </div>
              {explain && <div className="mt-3 rounded-lg bg-slate-50 p-3 text-sm"><div className="mb-1 text-xs text-slate-500">Agent ({explain.mode}) — advice only</div>{explain.summary}<ul className="mt-1 list-disc pl-5">{(explain.findings ?? []).map((f: string, i: number) => <li key={i}>{f}</li>)}</ul></div>}
            </Card>
            <Card title="Attempts">
              <Table rows={p.attempts} columns={[
                { header: "#", cell: (r) => r.attempt_number }, { header: "Provider", cell: (r) => r.provider_id }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
                { header: "Failure", cell: (r) => r.failure_code ?? "—" }, { header: "Latency", cell: (r) => formatMs(r.latency_ms) }, { header: "Routing decision", cell: (r) => r.routing_decision ? <Json value={r.routing_decision} /> : "—" },
              ]} />
            </Card>
            <Card title="Timeline">
              <Table rows={[...(p.events ?? [])].reverse()} columns={[
                { header: "When", cell: (r) => formatDate(r.created_at) }, { header: "Event", cell: (r) => r.event_type }, { header: "From → To", cell: (r) => `${r.previous_status ?? "—"} → ${r.new_status ?? "—"}` },
                { header: "Data", cell: (r) => r.event_data && Object.keys(r.event_data).length ? <Json value={r.event_data} /> : "—" },
              ]} />
            </Card>
            {p.refunds?.length > 0 && <Card title="Refunds"><Table rows={p.refunds} columns={[
              { header: "Refund", cell: (r) => <span className="font-mono text-xs">{r.refund_id}</span> }, { header: "Amount", cell: (r) => formatPaise(r.amount_paise) }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> }, { header: "Reason", cell: (r) => r.reason ?? "—" }]} /></Card>}
          </div>
        )}
      </Loadable>
    </>
  );
}
