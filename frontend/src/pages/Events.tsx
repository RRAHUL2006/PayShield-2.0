import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, inputClass, Json, Loadable, Notice, PageHeader, Stat, StatusBadge, Table } from "../components/ui";
import { formatDate, type Row } from "../lib/format";

export default function Events() {
  const { can } = useAuth();
  const [status, setStatus] = useState("");
  const outbox = useApi<Row>("/events/outbox", { status, limit: 100 }, 8000);
  const [dlqStatus, setDlqStatus] = useState("OPEN");
  const dlq = useApi<Row[]>("/dead-letters", { status: dlqStatus, limit: 100 }, 8000);
  const act = useAction();
  const [reasons, setReasons] = useState<Record<number, string>>({});
  const mayAct = can("ADMIN", "OPERATOR");
  const stats = outbox.data?.stats ?? {};
  return (
    <>
      <PageHeader title="Events & Dead-letter queue" subtitle="State changes and their events are written in the same database transaction (transactional outbox), then published at-least-once and de-duplicated by consumers. Items that keep failing land in the dead-letter queue for a person." />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        {["PENDING", "PUBLISHED", "FAILED", "DEAD"].map((k) => <Stat key={k} label={k} value={stats[k] ?? 0} tone={k === "DEAD" && stats[k] ? "bad" : k === "PENDING" && stats[k] > 100 ? "warn" : undefined} />)}
      </div>
      <Card title="Dead-letter queue" actions={<select aria-label="DLQ status" className={`${inputClass} !w-36`} value={dlqStatus} onChange={(e) => setDlqStatus(e.target.value)}>{["", "OPEN", "REPLAYED", "DISCARDED"].map((s) => <option key={s} value={s}>{s || "All"}</option>)}</select>}>
        <Loadable loading={dlq.loading} error={dlq.error} data={dlq.data}><Table rows={dlq.data} empty="Nothing in the dead-letter queue." columns={[
          { header: "#", cell: (r) => r.id }, { header: "Source", cell: (r) => r.source }, { header: "Ref", cell: (r) => <span className="font-mono text-xs">{r.ref_id}</span> }, { header: "Error", cell: (r) => <span className="text-xs">{r.error}</span> },
          { header: "Attempts", cell: (r) => r.attempts }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> }, { header: "Payload", cell: (r) => <Json value={r.payload} /> },
          { header: "Action", cell: (r) => r.status !== "OPEN" ? (r.resolution ?? "—") : !mayAct ? null : (
            <div className="flex flex-col gap-1"><input aria-label={`Discard reason ${r.id}`} className={inputClass} placeholder="Reason (needed to discard)" value={reasons[r.id] ?? ""} onChange={(e) => setReasons({ ...reasons, [r.id]: e.target.value })} />
              <div className="flex gap-1"><Button onClick={async () => { if (await act.exec(() => api(`/dead-letters/${r.id}/replay`, { method: "POST" }), "Replayed.")) dlq.reload(); }}>Replay</Button>
                <Button variant="danger" disabled={(reasons[r.id] ?? "").trim().length < 3} onClick={async () => { if (await act.exec(() => api(`/dead-letters/${r.id}/discard`, { body: { reason: reasons[r.id] } }), "Discarded.")) dlq.reload(); }}>Discard</Button></div></div>) },
        ]} /></Loadable>
      </Card>
      <Card title="Outbox events" className="mt-4" actions={<select aria-label="Outbox status" className={`${inputClass} !w-36`} value={status} onChange={(e) => setStatus(e.target.value)}>{["", "PENDING", "PUBLISHED", "FAILED", "DEAD"].map((s) => <option key={s} value={s}>{s || "All"}</option>)}</select>}>
        <Loadable loading={outbox.loading} error={outbox.error} data={outbox.data}><Table rows={outbox.data?.events} empty="No events." columns={[
          { header: "#", cell: (r) => r.id }, { header: "Type", cell: (r) => r.event_type }, { header: "Aggregate", cell: (r) => <span className="font-mono text-xs">{r.aggregate_id}</span> }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
          { header: "Attempts", cell: (r) => r.attempts }, { header: "Created", cell: (r) => formatDate(r.created_at) }, { header: "Payload", cell: (r) => <Json value={r.payload} /> }]} /></Loadable>
      </Card>
    </>
  );
}
