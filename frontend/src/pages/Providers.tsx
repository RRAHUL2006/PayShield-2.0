import { useState } from "react";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Badge, Button, Card, ErrorBox, Field, inputClass, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, formatMs, pct, type Row } from "../lib/format";

const STRATEGIES = ["reliability", "speed", "cost", "balanced", "adaptive"];

export default function Providers() {
  const { can } = useAuth();
  const prov = useApi<Row[]>("/providers", undefined, 10000);
  const policy = useApi<Row>("/routing/policy");
  const [strategy, setStrategy] = useState("balanced");
  const rec = useApi<Row>("/routing/recommendation", { strategy });
  const act = useAction();
  const [proposal, setProposal] = useState("reliability");
  const [why, setWhy] = useState("");

  async function toggle(p: Row) {
    if (await act.exec(() => api(`/providers/${p.provider_id}`, { method: "PATCH", body: { enabled: !p.enabled } }), `${p.name} ${p.enabled ? "disabled" : "enabled"}.`)) prov.reload();
  }
  async function resetCircuit(p: Row) {
    if (await act.exec(() => api(`/providers/${p.provider_id}/circuit/reset`, { method: "POST" }), `Circuit for ${p.name} reset.`)) prov.reload();
  }
  return (
    <>
      <PageHeader title="Providers & Routing" subtitle="Routing is deterministic: a scored ranking with a circuit breaker per provider. AI may recommend a change, but a policy change needs human approval." />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      <Loadable loading={prov.loading} error={prov.error} data={prov.data}>
        <div className="grid gap-3 md:grid-cols-3">
          {(prov.data ?? []).map((p) => (
            <Card key={p.provider_id} title={p.name} actions={<Badge tone={p.circuit?.state === "CLOSED" ? "good" : p.circuit?.state === "HALF_OPEN" ? "warn" : "bad"}>circuit {p.circuit?.state}</Badge>}>
              <div className="space-y-1 text-sm text-slate-600">
                <div>{p.enabled ? <Badge tone="good">enabled</Badge> : <Badge tone="bad">disabled</Badge>} <span className="ml-1 text-xs">{p.idempotent_execution ? "idempotent" : "not idempotent"} · {p.authoritative_lookup ? "authoritative lookup" : "no lookup"}</span></div>
                <div>Observed success {pct(p.observed?.success_rate)} ({p.observed?.attempts ?? 0} attempts)</div>
                <div>Latency avg {formatMs(p.observed?.avg_latency_ms)} · p95 {formatMs(p.observed?.p95_latency_ms)}</div>
                <div>Cost {p.cost_paise} paise · consecutive failures {p.circuit?.consecutive_failures ?? 0}</div>
                <div className="text-xs">Methods: {(p.supported_methods ?? []).join(", ")}</div>
              </div>
              {can("ADMIN", "OPERATOR") && <div className="mt-3 flex gap-2"><Button disabled={act.busy} onClick={() => toggle(p)}>{p.enabled ? "Disable" : "Enable"}</Button>{p.circuit?.state !== "CLOSED" && <Button disabled={act.busy} onClick={() => resetCircuit(p)}>Reset circuit</Button>}</div>}
            </Card>
          ))}
        </div>
      </Loadable>
      <div className="mt-4 grid gap-4 lg:grid-cols-2">
        <Card title="Routing recommendation" actions={<select aria-label="Strategy" className={`${inputClass} !w-40`} value={strategy} onChange={(e) => setStrategy(e.target.value)}>{STRATEGIES.map((s) => <option key={s}>{s}</option>)}</select>}>
          <Loadable loading={rec.loading} error={rec.error} data={rec.data}>
            {rec.data && <>
              <p className="mb-2 text-sm">Selected: <b>{rec.data.selected}</b></p>
              <div className="h-48"><ResponsiveContainer width="100%" height="100%"><BarChart data={rec.data.ranking ?? []}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="provider_id" fontSize={11} /><YAxis domain={[0, 1]} fontSize={11} /><Tooltip /><Bar dataKey="score" fill="#4f46e5" /></BarChart></ResponsiveContainer></div>
              <Table rows={rec.data.ranking} columns={[{ header: "Provider", cell: (r) => r.provider_id }, { header: "Score", cell: (r) => r.score }, { header: "Success", cell: (r) => pct(r.success_rate) }, { header: "Latency", cell: (r) => formatMs(r.latency_ms) }, { header: "Penalty", cell: (r) => r.penalty }]} />
            </>}
          </Loadable>
        </Card>
        <Card title="Routing policy">
          <Loadable loading={policy.loading} error={policy.error} data={policy.data}>
            {policy.data && <>
              <p className="text-sm">Active: <b>{policy.data.active?.strategy}</b> (v{policy.data.active?.version}) · weights {JSON.stringify(policy.data.active?.weights)}</p>
              {can("ADMIN", "OPERATOR") && (
                <form className="mt-3 border-t border-slate-100 pt-3" onSubmit={async (e) => { e.preventDefault(); if (await act.exec(() => api("/config/routing-policy/proposals", { body: { strategy: proposal, reason: why || undefined } }), "Proposal created. An approver must approve it on the Approvals page.")) policy.reload(); }}>
                  <div className="flex flex-wrap items-end gap-2">
                    <Field label="Propose strategy"><select className={`${inputClass} !w-40`} value={proposal} onChange={(e) => setProposal(e.target.value)}>{STRATEGIES.map((s) => <option key={s}>{s}</option>)}</select></Field>
                    <Field label="Reason"><input className={`${inputClass} !w-60`} value={why} onChange={(e) => setWhy(e.target.value)} /></Field>
                    <Button type="submit" disabled={act.busy} className="mb-3">Propose change</Button>
                  </div>
                </form>)}
              <h3 className="mb-1 mt-3 text-xs font-semibold uppercase text-slate-500">History</h3>
              <Table rows={policy.data.history} columns={[{ header: "v", cell: (r) => r.version }, { header: "Strategy", cell: (r) => r.strategy }, { header: "By", cell: (r) => r.created_by }, { header: "When", cell: (r) => formatDate(r.created_at) }, { header: "", cell: (r) => r.active ? <StatusBadge status="OK" /> : null }]} />
            </>}
          </Loadable>
        </Card>
      </div>
    </>
  );
}
