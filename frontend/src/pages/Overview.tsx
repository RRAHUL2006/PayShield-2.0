import { Bar, BarChart, CartesianGrid, Cell, Legend, Line, LineChart, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useApi } from "../hooks";
import { Card, Loadable, PageHeader, Stat } from "../components/ui";
import { formatMs, formatPaise, pct, type Row } from "../lib/format";

const COLORS = ["#4f46e5", "#0891b2", "#16a34a", "#d97706", "#dc2626", "#7c3aed"];

export default function Overview() {
  const s = useApi<Row>("/analytics/summary", undefined, 15000);
  const p = useApi<Row[]>("/analytics/providers", undefined, 15000);
  const d = s.data;
  return (
    <>
      <PageHeader title="Overview" subtitle="Live numbers from the database. Money is shown in rupees; amounts are stored as integer paise." />
      <Loadable loading={s.loading} error={s.error} data={d}>
        {d && (
          <>
            <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
              <Stat label="Success rate" value={pct(d.success_rate)} tone={d.success_rate !== null && d.success_rate < 90 ? "warn" : "good"} />
              <Stat label="Transactions" value={d.total_transactions} hint={`${d.successful_payments} succeeded · ${d.failed_payments} failed`} />
              <Stat label="Successful volume" value={formatPaise(d.successful_volume_paise)} hint={`Refunded ${formatPaise(d.refunded_volume_paise)}`} />
              <Stat label="Unresolved volume" value={formatPaise(d.unresolved_volume_paise)} tone={d.unresolved_volume_paise ? "warn" : undefined} hint="Outcome not yet certain" />
              <Stat label="Pending approvals" value={d.pending_approvals} tone={d.pending_approvals ? "warn" : undefined} />
              <Stat label="Open recon cases" value={d.open_reconciliation_cases} tone={d.open_reconciliation_cases ? "warn" : undefined} />
              <Stat label="Dead letters" value={d.unresolved_dead_letters} tone={d.unresolved_dead_letters ? "bad" : undefined} />
              <Stat label="Open circuits" value={d.open_circuits} tone={d.open_circuits ? "bad" : undefined} hint={`Outbox backlog ${d.outbox_backlog} · webhooks ${d.webhook_backlog}`} />
            </div>
            <div className="mt-4 grid gap-4 lg:grid-cols-2">
              <Card title="Daily volume (₹) — last 7 days">
                <div className="h-64"><ResponsiveContainer width="100%" height="100%">
                  <LineChart data={(d.daily ?? []).map((r: Row) => ({ ...r, rupees: Math.round(r.volume_paise / 100) }))}>
                    <CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="day" fontSize={11} /><YAxis fontSize={11} /><Tooltip />
                    <Line type="monotone" dataKey="rupees" stroke="#4f46e5" strokeWidth={2} name="Volume ₹" />
                  </LineChart></ResponsiveContainer></div>
              </Card>
              <Card title="Daily outcomes">
                <div className="h-64"><ResponsiveContainer width="100%" height="100%">
                  <BarChart data={d.daily ?? []}><CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="day" fontSize={11} /><YAxis allowDecimals={false} fontSize={11} /><Tooltip /><Legend />
                    <Bar dataKey="successful" stackId="a" fill="#16a34a" name="Succeeded" /><Bar dataKey="failed" stackId="a" fill="#dc2626" name="Failed" /></BarChart></ResponsiveContainer></div>
              </Card>
              <Card title="Payment methods">
                <div className="h-56"><ResponsiveContainer width="100%" height="100%">
                  <PieChart><Pie data={d.methods ?? []} dataKey="count" nameKey="method" outerRadius={80} label>{(d.methods ?? []).map((_: Row, i: number) => <Cell key={i} fill={COLORS[i % COLORS.length]} />)}</Pie><Tooltip /><Legend /></PieChart></ResponsiveContainer></div>
              </Card>
              <Card title="Failure categories">
                <div className="h-56"><ResponsiveContainer width="100%" height="100%">
                  <BarChart data={d.failure_categories ?? []} layout="vertical"><CartesianGrid strokeDasharray="3 3" /><XAxis type="number" allowDecimals={false} fontSize={11} /><YAxis type="category" dataKey="category" width={150} fontSize={11} /><Tooltip /><Bar dataKey="count" fill="#d97706" /></BarChart></ResponsiveContainer></div>
              </Card>
            </div>
            <Card title="Provider performance" className="mt-4">
              <Loadable loading={p.loading} error={p.error} data={p.data}>
                <div className="grid gap-3 md:grid-cols-3">
                  {(p.data ?? []).map((r) => (
                    <div key={r.provider_id} className="rounded-lg border border-slate-200 p-3 text-sm">
                      <div className="font-medium">{r.name} {!r.enabled && <span className="text-xs text-slate-400">(disabled)</span>}</div>
                      <div className="mt-1 text-slate-600">Success {pct(r.success_rate)} · {r.attempts} attempts</div>
                      <div className="text-slate-500">avg {formatMs(r.avg_latency_ms)} · p95 {formatMs(r.p95_latency_ms)}</div>
                      <div className="text-xs text-slate-500">{r.unknown_outcomes} unknown · {r.infrastructure_failures} infra failures</div>
                    </div>
                  ))}
                </div>
              </Loadable>
            </Card>
          </>
        )}
      </Loadable>
    </>
  );
}
