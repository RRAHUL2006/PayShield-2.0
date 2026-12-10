import { useState } from "react";
import { Link } from "react-router-dom";
import { useApi } from "../hooks";
import { Card, Loadable, PageHeader, StatusBadge, Table, inputClass } from "../components/ui";
import { formatDate, formatPaise, type Row } from "../lib/format";

const STATUSES = ["", "PENDING_APPROVAL", "APPROVED", "EXECUTING", "COMPLETED", "FAILED", "REJECTED", "EXPIRED", "UNKNOWN"];

export default function Refunds() {
  const [status, setStatus] = useState("");
  const q = useApi<Row[]>("/refunds", { status, limit: 200 }, 10000);
  return (
    <>
      <PageHeader title="Refunds" subtitle="Refunds never run automatically. Each needs a human approval; an UNKNOWN refund keeps its amount reserved until the provider confirms the outcome." />
      <Card actions={<select aria-label="Status filter" className={`${inputClass} !w-52`} value={status} onChange={(e) => setStatus(e.target.value)}>{STATUSES.map((s) => <option key={s} value={s}>{s ? s.replaceAll("_", " ") : "All statuses"}</option>)}</select>}>
        <Loadable loading={q.loading} error={q.error} data={q.data}>
          <Table rows={q.data} empty="No refunds." columns={[
            { header: "Refund", cell: (r) => <span className="font-mono text-xs">{r.refund_id}</span> },
            { header: "Payment", cell: (r) => <Link className="font-mono text-xs text-indigo-600 hover:underline" to={`/payments/${r.payment_id}`}>{r.payment_id}</Link> },
            { header: "Amount", cell: (r) => formatPaise(r.amount_paise) }, { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
            { header: "Requested by", cell: (r) => r.requested_by }, { header: "Approval", cell: (r) => r.approval_request_id ?? "—" }, { header: "Created", cell: (r) => formatDate(r.created_at) },
          ]} />
        </Loadable>
      </Card>
    </>
  );
}
