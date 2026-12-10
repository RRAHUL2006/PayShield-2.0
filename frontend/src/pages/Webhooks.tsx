import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, Field, inputClass, Json, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, type Row } from "../lib/format";

export default function Webhooks() {
  const { can } = useAuth();
  const eps = useApi<Row[]>("/webhooks");
  const [status, setStatus] = useState("");
  const dels = useApi<Row[]>("/webhooks/deliveries", { status, limit: 100 }, 8000);
  const act = useAction();
  const [url, setUrl] = useState("");
  const [desc, setDesc] = useState("");
  const [types, setTypes] = useState("");
  const [secret, setSecret] = useState<string | null>(null);
  const mayManage = can("ADMIN", "OPERATOR");

  async function create(e: React.FormEvent) {
    e.preventDefault();
    const r = await act.exec(() => api<Row>("/webhooks", { body: { url, description: desc || undefined, event_types: types.split(",").map((t) => t.trim()).filter(Boolean) } }), "Endpoint created.");
    if (r) { setSecret(r.secret ?? null); setUrl(""); setDesc(""); setTypes(""); eps.reload(); }
  }
  return (
    <>
      <PageHeader title="Webhooks" subtitle="Signed (HMAC-SHA256) deliveries with retries, backoff, a dead-letter state and replay. Payloads carry no personal data." />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      {secret && <div role="alert" className="mb-3 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm">Signing secret (shown once — copy it now): <code className="break-all font-mono">{secret}</code> <Button variant="ghost" onClick={() => setSecret(null)}>Dismiss</Button></div>}
      {mayManage && <Card title="Add endpoint" className="mb-4"><form onSubmit={create} className="grid gap-2 md:grid-cols-4 md:items-end">
        <Field label="URL (https)"><input className={inputClass} required value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://example.com/hooks" /></Field>
        <Field label="Description"><input className={inputClass} value={desc} onChange={(e) => setDesc(e.target.value)} /></Field>
        <Field label="Event types" hint="Comma-separated; empty = all public events"><input className={inputClass} value={types} onChange={(e) => setTypes(e.target.value)} placeholder="PAYMENT_SUCCEEDED,REFUND_SUCCEEDED" /></Field>
        <Button type="submit" variant="primary" disabled={act.busy} className="mb-3">Create</Button></form></Card>}
      <Card title="Endpoints"><Loadable loading={eps.loading} error={eps.error} data={eps.data}><Table rows={eps.data} empty="No endpoints." columns={[
        { header: "URL", cell: (r) => <span className="break-all text-xs">{r.url}</span> }, { header: "Events", cell: (r) => (r.event_types?.length ? r.event_types.join(", ") : "all") },
        { header: "Enabled", cell: (r) => <StatusBadge status={r.enabled ? "OK" : "DISABLED"} tone={r.enabled ? "good" : "neutral"} /> },
        { header: "", cell: (r) => mayManage ? <Button onClick={async () => { if (await act.exec(() => api(`/webhooks/${r.id}`, { method: "PATCH", query: { enabled: !r.enabled } }))) eps.reload(); }}>{r.enabled ? "Disable" : "Enable"}</Button> : null }]} /></Loadable></Card>
      <Card title="Deliveries" className="mt-4" actions={<select aria-label="Status filter" className={`${inputClass} !w-40`} value={status} onChange={(e) => setStatus(e.target.value)}>{["", "PENDING", "DELIVERED", "DEAD"].map((s) => <option key={s} value={s}>{s || "All"}</option>)}</select>}>
        <Loadable loading={dels.loading} error={dels.error} data={dels.data}><Table rows={dels.data} empty="No deliveries." columns={[
          { header: "#", cell: (r) => r.id }, { header: "Event", cell: (r) => r.event_type }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> }, { header: "Attempts", cell: (r) => r.attempts },
          { header: "HTTP", cell: (r) => r.last_http_status ?? "—" }, { header: "Last error", cell: (r) => r.last_error ?? "—" }, { header: "Next", cell: (r) => formatDate(r.next_attempt_at) },
          { header: "Payload", cell: (r) => <Json value={r.payload} /> },
          { header: "", cell: (r) => !mayManage ? null : <div className="flex gap-1">
            {r.status === "DEAD" && <Button onClick={async () => { if (await act.exec(() => api(`/webhooks/deliveries/${r.id}/retry`, { method: "POST" }), "Re-queued.")) dels.reload(); }}>Retry</Button>}
            <Button onClick={async () => { if (await act.exec(() => api(`/webhooks/deliveries/${r.id}/replay`, { method: "POST" }), "Replay queued as a new delivery.")) dels.reload(); }}>Replay</Button></div> }]} /></Loadable></Card>
    </>
  );
}
