import { useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, download } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, Field, inputClass, Loadable, PageHeader, Stat, Table } from "../components/ui";
import { formatDate, formatMs, pct, type Row } from "../lib/format";

export default function Simulator() {
  const { can } = useAuth();
  const scen = useApi<Row>("/simulator/scenarios");
  const runs = useApi<Row[]>("/simulator/runs", { limit: 15 });
  const [count, setCount] = useState(100);
  const [concurrency, setConcurrency] = useState(8);
  const [strategy, setStrategy] = useState("");
  const [mix, setMix] = useState<Record<string, number> | null>(null);
  const [report, setReport] = useState<{ id: number; data: Row } | null>(null);
  const act = useAction();
  const dl = useAction();
  const effectiveMix = mix ?? scen.data?.default_mix ?? {};

  async function run() {
    const r = await act.exec(() => api<Row>("/simulator/run", { body: { count, concurrency, ...(strategy ? { routing_strategy: strategy } : {}), scenario_mix: effectiveMix } }));
    if (r) { setReport({ id: r.run_id, data: r.report }); runs.reload(); }
  }
  async function open(id: number) {
    const r = await act.exec(() => api<Row>(`/simulator/runs/${id}`));
    if (r) setReport({ id, data: r.report });
  }
  const d = report?.data;
  const scenarioRows: Row[] = d ? Object.entries(d.by_scenario as Row).map(([k, v]) => ({ scenario: k, ...(v as Row) })) : [];
  const providerRows: Row[] = d ? Object.entries(d.by_provider as Row).map(([k, v]) => ({ provider: k, ...(v as Row) })) : [];
  return (
    <>
      <PageHeader title="Traffic Simulator" subtitle="Sends sandbox payments through the real pipeline (routing, retries, recovery) and measures latency percentiles. Nothing here touches a real provider." />
      <ErrorBox message={act.error ?? dl.error} />
      {can("ADMIN", "OPERATOR") && (
        <Card title="Configure a run" className="mb-4">
          <div className="grid gap-3 md:grid-cols-3">
            <Field label="Payments"><input className={inputClass} type="number" min={1} max={5000} value={count} onChange={(e) => setCount(Math.max(1, Number(e.target.value) || 1))} /></Field>
            <Field label="Concurrency"><input className={inputClass} type="number" min={1} max={64} value={concurrency} onChange={(e) => setConcurrency(Math.max(1, Math.min(64, Number(e.target.value) || 1)))} /></Field>
            <Field label="Routing strategy"><select className={inputClass} value={strategy} onChange={(e) => setStrategy(e.target.value)}>{["", "reliability", "speed", "cost", "balanced", "adaptive"].map((s) => <option key={s} value={s}>{s || "Active policy"}</option>)}</select></Field>
          </div>
          <h3 className="mb-1 text-xs font-semibold uppercase text-slate-500">Scenario mix (relative weights)</h3>
          <div className="grid gap-2 md:grid-cols-3">
            {Object.entries(scen.data?.scenarios ?? {}).map(([k, desc]) => (
              <label key={k} className="text-xs" title={String(desc)}><span className="block font-medium text-slate-700">{k}</span>
                <input aria-label={`Weight ${k}`} className={inputClass} type="number" min={0} value={effectiveMix[k] ?? 0} onChange={(e) => setMix({ ...effectiveMix, [k]: Math.max(0, Number(e.target.value) || 0) })} /></label>))}
          </div>
          <Button variant="primary" className="mt-3" disabled={act.busy} onClick={run}>{act.busy ? "Running… (this can take a while)" : "Run simulation"}</Button>
        </Card>)}
      {d && report && (
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4 lg:grid-cols-6">
            <Stat label="Payments" value={d.total} /><Stat label="Success rate" value={pct(d.success_rate)} /><Stat label="Throughput" value={d.throughput_per_second != null ? `${d.throughput_per_second}/s` : "—"} />
            <Stat label="p50" value={formatMs(d.latency_ms.p50)} /><Stat label="p95" value={formatMs(d.latency_ms.p95)} /><Stat label="p99" value={formatMs(d.latency_ms.p99)} />
            <Stat label="Retried" value={d.retried_payments} hint={`${d.total_attempts} attempts`} /><Stat label="Unresolved" value={d.unresolved} tone={d.unresolved ? "warn" : undefined} /><Stat label="Errors" value={d.errors} tone={d.errors ? "bad" : undefined} />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <Card title="Outcome by scenario"><div className="h-60"><ResponsiveContainer width="100%" height="100%"><BarChart data={scenarioRows}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="scenario" fontSize={10} interval={0} angle={-20} height={60} textAnchor="end" /><YAxis allowDecimals={false} fontSize={11} /><Tooltip /><Legend /><Bar dataKey="succeeded" stackId="a" fill="#16a34a" /><Bar dataKey="failed" stackId="a" fill="#dc2626" /></BarChart></ResponsiveContainer></div></Card>
            <Card title="Latency percentiles (ms)"><div className="h-60"><ResponsiveContainer width="100%" height="100%"><BarChart data={["p50", "p90", "p95", "p99", "max"].map((k) => ({ k, ms: d.latency_ms[k] }))}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="k" /><YAxis fontSize={11} /><Tooltip /><Bar dataKey="ms" fill="#4f46e5" /></BarChart></ResponsiveContainer></div></Card>
          </div>
          <Card title="By provider"><Table rows={providerRows} columns={[{ header: "Provider", cell: (r) => r.provider }, { header: "Payments", cell: (r) => r.total }, { header: "Succeeded", cell: (r) => r.succeeded }, { header: "Failed", cell: (r) => r.failed }, { header: "Success rate", cell: (r) => pct(r.success_rate) }, { header: "p95", cell: (r) => formatMs(r.p95_ms) }]} /></Card>
          <div className="flex gap-2">
            <Button onClick={() => dl.exec(() => download(`/simulator/runs/${report.id}/report.csv`, `simulation-${report.id}.csv`))}>Download CSV</Button>
            <Button onClick={() => dl.exec(() => download(`/simulator/runs/${report.id}/report.json`, `simulation-${report.id}.json`))}>Download JSON</Button>
          </div>
        </div>)}
      <Card title="Previous runs" className="mt-4"><Loadable loading={runs.loading} error={runs.error} data={runs.data}><Table rows={runs.data} empty="No runs yet." onRowClick={(r) => open(r.id)} columns={[
        { header: "Run", cell: (r) => r.id }, { header: "When", cell: (r) => formatDate(r.created_at) }, { header: "Payments", cell: (r) => r.completed_count }, { header: "Success", cell: (r) => pct(r.summary?.success_rate) },
        { header: "p95", cell: (r) => formatMs(r.summary?.latency_ms?.p95) }, { header: "Status", cell: (r) => r.status }]} /></Loadable></Card>
    </>
  );
}
