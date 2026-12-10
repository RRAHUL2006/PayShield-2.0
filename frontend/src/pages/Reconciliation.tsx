import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, Field, inputClass, Json, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, type Row } from "../lib/format";

export default function Reconciliation() {
  const { can } = useAuth();
  const [status, setStatus] = useState("OPEN");
  const cases = useApi<Row[]>("/reconciliation/cases", { status, limit: 200 }, 10000);
  const runs = useApi<Row[]>("/reconciliation/runs", { limit: 20 });
  const providers = useApi<Row[]>("/providers");
  const act = useAction();
  const [provider, setProvider] = useState("");
  const [csv, setCsv] = useState("");
  const [notes, setNotes] = useState<Record<string, string>>({});
  const mayAct = can("ADMIN", "OPERATOR");

  async function run() {
    const id = provider || providers.data?.[0]?.provider_id;
    if (!id) return;
    const r = await act.exec(() => api<Row>("/reconciliation/run", { body: { provider_id: id } }), "Reconciliation finished.");
    if (r) { cases.reload(); runs.reload(); }
  }
  async function resolve(c: Row, dismiss: boolean) {
    const text = (notes[c.case_id] ?? "").trim();
    if (text.length < 3) return;
    if (await act.exec(() => api(`/reconciliation/cases/${c.case_id}/resolve`, { body: { resolution: text, dismiss } }), `${c.case_id} ${dismiss ? "dismissed" : "resolved"}.`)) cases.reload();
  }
  return (
    <>
      <PageHeader title="Reconciliation" subtitle="Compares our records with each provider's. Safe cases can be settled automatically; anything involving money differences needs a person to resolve it and record why." />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      {mayAct && (
        <Card title="Run or import" className="mb-4">
          <div className="flex flex-wrap items-end gap-2">
            <Field label="Provider"><select className={`${inputClass} !w-48`} value={provider} onChange={(e) => setProvider(e.target.value)}>{(providers.data ?? []).map((p) => <option key={p.provider_id} value={p.provider_id}>{p.name}</option>)}</select></Field>
            <Button variant="primary" disabled={act.busy} onClick={run} className="mb-3">Run reconciliation</Button>
          </div>
          <Field label="Or paste a provider settlement CSV" hint="Imported rows only open cases; they never auto-resolve."><textarea className={`${inputClass} h-20 font-mono text-xs`} value={csv} onChange={(e) => setCsv(e.target.value)} placeholder="payment_id,provider_reference,status,amount_paise,..." /></Field>
          <Button disabled={act.busy || !csv.trim()} onClick={async () => { if (await act.exec(() => api("/reconciliation/import", { body: { filename: "pasted.csv", csv } }), "CSV imported.")) { setCsv(""); cases.reload(); runs.reload(); } }}>Import CSV</Button>
        </Card>)}
      <Card title="Cases" actions={<select aria-label="Status filter" className={`${inputClass} !w-40`} value={status} onChange={(e) => setStatus(e.target.value)}>{["", "OPEN", "ESCALATED", "RESOLVED", "DISMISSED"].map((s) => <option key={s} value={s}>{s || "All"}</option>)}</select>}>
        <Loadable loading={cases.loading} error={cases.error} data={cases.data}>
          <Table rows={cases.data} empty="No cases. Everything matches." columns={[
            { header: "Case", cell: (r) => <span className="font-mono text-xs">{r.case_id}</span> }, { header: "Type", cell: (r) => r.case_type },
            { header: "Payment", cell: (r) => <span className="font-mono text-xs">{r.payment_id ?? "—"}</span> }, { header: "Provider", cell: (r) => r.provider_id ?? "—" },
            { header: "Status", cell: (r) => <StatusBadge status={r.status} /> }, { header: "Evidence", cell: (r) => <Json value={{ internal: r.internal_snapshot, provider: r.provider_snapshot, evidence: r.evidence }} /> },
            { header: "Resolve", cell: (r) => !mayAct || !["OPEN", "ESCALATED"].includes(r.status) ? (r.resolution ?? "—") : (
              <div className="flex flex-col gap-1"><input aria-label={`Resolution ${r.case_id}`} className={inputClass} placeholder="Why is this resolved?" value={notes[r.case_id] ?? ""} onChange={(e) => setNotes({ ...notes, [r.case_id]: e.target.value })} />
                <div className="flex gap-1"><Button disabled={act.busy || (notes[r.case_id] ?? "").trim().length < 3} onClick={() => resolve(r, false)}>Resolve</Button><Button variant="ghost" disabled={act.busy || (notes[r.case_id] ?? "").trim().length < 3} onClick={() => resolve(r, true)}>Dismiss</Button></div></div>) },
          ]} />
        </Loadable>
      </Card>
      <Card title="Recent runs" className="mt-4"><Table rows={runs.data} empty="No runs yet." columns={[
        { header: "Run", cell: (r) => r.id }, { header: "Provider", cell: (r) => r.provider_id ?? r.filename ?? "—" }, { header: "Trigger", cell: (r) => r.trigger }, { header: "Rows", cell: (r) => r.total_rows },
        { header: "Matched", cell: (r) => r.matched_rows }, { header: "Cases", cell: (r) => r.cases_opened }, { header: "Auto-resolved", cell: (r) => r.auto_resolved }, { header: "Escalated", cell: (r) => r.escalated }, { header: "When", cell: (r) => formatDate(r.started_at ?? r.created_at) }]} /></Card>
    </>
  );
}
