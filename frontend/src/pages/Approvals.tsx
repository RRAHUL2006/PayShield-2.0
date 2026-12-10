import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, inputClass, Json, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, formatPaise, type Row } from "../lib/format";

export default function Approvals() {
  const { me, can } = useAuth();
  const [status, setStatus] = useState("PENDING");
  const q = useApi<Row[]>("/approvals", { status, limit: 200 }, 8000);
  const act = useAction();
  const [reasons, setReasons] = useState<Record<string, string>>({});

  async function decide(r: Row, approve: boolean) {
    const path = `/approvals/${r.request_id}/${approve ? "approve" : "reject"}`;
    const body = approve ? undefined : { reason: reasons[r.request_id] || "rejected from dashboard" };
    const ok = await act.exec(() => api(path, { method: "POST", body: body ?? {} }), approve ? `${r.request_id} approved.` : `${r.request_id} rejected.`);
    if (ok) q.reload();
  }

  return (
    <>
      <PageHeader title="Approvals" subtitle="Four-eyes control: the person who requested something can never approve it. Approvals are limited by your role and per-user amount limit; a request expires if nobody decides." />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      <Card actions={<select aria-label="Status filter" className={`${inputClass} !w-44`} value={status} onChange={(e) => setStatus(e.target.value)}>{["", "PENDING", "APPROVED", "REJECTED", "EXPIRED"].map((s) => <option key={s} value={s}>{s || "All"}</option>)}</select>}>
        <Loadable loading={q.loading} error={q.error} data={q.data}>
          <Table rows={q.data} empty="No approval requests." columns={[
            { header: "Request", cell: (r) => <span className="font-mono text-xs">{r.request_id}</span> },
            { header: "Kind", cell: (r) => r.kind }, { header: "Subject", cell: (r) => <><div className="font-mono text-xs">{r.entity_id}</div><Json value={r.params} /></> },
            { header: "Amount", cell: (r) => r.amount_paise != null ? formatPaise(r.amount_paise) : "—" },
            { header: "Requested by", cell: (r) => r.requested_by }, { header: "Expires", cell: (r) => formatDate(r.expires_at) },
            { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
            { header: "Decision", cell: (r) => r.status !== "PENDING" ? (r.reviewer_email ?? "—") : !can("ADMIN", "APPROVER") ? <span className="text-xs text-slate-500">Approver role required</span>
              : r.requested_by === me?.email ? <span className="text-xs text-slate-500">You requested this; another person must decide</span> : (
              <div className="flex flex-col gap-1">
                <input aria-label={`Reject reason ${r.request_id}`} className={inputClass} placeholder="Reason (for reject)" value={reasons[r.request_id] ?? ""} onChange={(e) => setReasons({ ...reasons, [r.request_id]: e.target.value })} />
                <div className="flex gap-1"><Button variant="primary" disabled={act.busy} onClick={() => decide(r, true)}>Approve</Button><Button variant="danger" disabled={act.busy} onClick={() => decide(r, false)}>Reject</Button></div>
              </div>) },
          ]} />
        </Loadable>
      </Card>
    </>
  );
}
