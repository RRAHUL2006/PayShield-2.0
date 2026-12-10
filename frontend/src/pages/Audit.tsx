import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, inputClass, Json, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, type Row } from "../lib/format";

export default function Audit() {
  const { can } = useAuth();
  const [action, setAction] = useState("");
  const [applied, setApplied] = useState("");
  const logs = useApi<Row[]>("/audit-logs", { action: applied, limit: 200 });
  const risk = useApi<Row[]>("/risk/assessments");
  const act = useAction();
  const tone = (l: string) => (l === "HIGH" ? "bad" : l === "MEDIUM" ? "warn" : "good");
  return (
    <>
      <PageHeader title="Audit & Risk" subtitle="Every sensitive action — approvals, refunds, config changes, agent runs, simulations — is recorded with who did it. Risk scores are deterministic rules, not a model."
        actions={can("ADMIN", "OPERATOR") && <Button disabled={act.busy} onClick={async () => { if (await act.exec(() => api("/risk/assess", { method: "POST" }), "Risk assessment finished.")) risk.reload(); }}>Assess recent payments</Button>} />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      <Card title="Risk assessments"><Loadable loading={risk.loading} error={risk.error} data={risk.data}><Table rows={risk.data} empty="No assessments yet." columns={[
        { header: "Payment", cell: (r) => <span className="font-mono text-xs">{r.payment_id}</span> }, { header: "Score", cell: (r) => r.score }, { header: "Level", cell: (r) => <StatusBadge status={r.level} tone={tone(r.level)} /> },
        { header: "Reasons", cell: (r) => (r.reasons ?? []).join("; ") || "—" }, { header: "When", cell: (r) => formatDate(r.assessed_at) }]} /></Loadable></Card>
      <Card title="Audit log" className="mt-4" actions={<form className="flex gap-2" onSubmit={(e) => { e.preventDefault(); setApplied(action.trim()); }}><input aria-label="Action filter" className={`${inputClass} !w-52`} placeholder="Action, e.g. APPROVAL_DECIDED" value={action} onChange={(e) => setAction(e.target.value)} /><Button type="submit">Filter</Button></form>}>
        <Loadable loading={logs.loading} error={logs.error} data={logs.data}><Table rows={logs.data} empty="No audit entries." columns={[
          { header: "When", cell: (r) => formatDate(r.created_at) }, { header: "Actor", cell: (r) => <>{r.actor}{r.actor_role ? <span className="text-xs text-slate-500"> ({r.actor_role})</span> : null}</> }, { header: "Action", cell: (r) => r.action },
          { header: "Entity", cell: (r) => <span className="font-mono text-xs">{r.entity_type}:{r.entity_id}</span> }, { header: "Details", cell: (r) => <Json value={r.details} /> }, { header: "Request", cell: (r) => <span className="font-mono text-xs">{r.request_id ?? "—"}</span> }]} /></Loadable>
      </Card>
    </>
  );
}
