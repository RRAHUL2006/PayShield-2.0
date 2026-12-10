import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { api, download } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, ErrorBox, Field, inputClass, Loadable, Modal, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, formatPaise, newIdempotencyKey, rupeesToPaise, type Row } from "../lib/format";

const STATUSES = ["", "CREATED", "VALIDATED", "PROCESSING", "PENDING", "SUCCEEDED", "FAILED", "REQUIRES_RECONCILIATION", "REFUND_PENDING", "PARTIALLY_REFUNDED", "REFUNDED"];
const METHODS = ["UPI", "Card", "Net Banking", "Wallet"];

export default function Payments() {
  const nav = useNavigate();
  const { can } = useAuth();
  const [status, setStatus] = useState("");
  const [search, setSearch] = useState("");
  const [applied, setApplied] = useState("");
  const [open, setOpen] = useState(false);
  const list = useApi<Row[]>("/payments", { status, search: applied, limit: 100 }, 10000);
  const dl = useAction();

  return (
    <>
      <PageHeader title="Payments" subtitle="Every payment moves through a deterministic state machine. Click a row for its full timeline."
        actions={<>
          <Button onClick={() => dl.exec(() => download("/payments/export.csv", "payments.csv"))}>Export CSV</Button>
          {can("ADMIN", "OPERATOR") && <Button variant="primary" onClick={() => setOpen(true)}>New payment</Button>}
        </>} />
      <ErrorBox message={dl.error} />
      <Card>
        <form className="mb-3 flex flex-wrap gap-2" onSubmit={(e) => { e.preventDefault(); setApplied(search.trim()); }}>
          <select aria-label="Status filter" className={`${inputClass} !w-52`} value={status} onChange={(e) => setStatus(e.target.value)}>
            {STATUSES.map((s) => <option key={s} value={s}>{s ? s.replaceAll("_", " ") : "All statuses"}</option>)}
          </select>
          <input aria-label="Search" className={`${inputClass} !w-64`} placeholder="Payment id, name or email" value={search} onChange={(e) => setSearch(e.target.value)} />
          <Button type="submit">Search</Button>
        </form>
        <Loadable loading={list.loading} error={list.error} data={list.data}>
          <Table rows={list.data} onRowClick={(r) => nav(`/payments/${r.payment_id}`)} empty="No payments match." columns={[
            { header: "Payment", cell: (r) => <span className="font-mono text-xs">{r.payment_id}</span> },
            { header: "Customer", cell: (r) => r.customer_name },
            { header: "Amount", cell: (r) => formatPaise(r.amount_paise, r.currency) },
            { header: "Method", cell: (r) => r.method },
            { header: "Provider", cell: (r) => r.provider_id ?? "—" },
            { header: "Attempts", cell: (r) => r.attempt_count },
            { header: "Status", cell: (r) => <StatusBadge status={r.status} /> },
            { header: "Created", cell: (r) => formatDate(r.created_at) },
          ]} />
        </Loadable>
      </Card>
      {open && <NewPayment onClose={() => setOpen(false)} onCreated={(id) => { setOpen(false); nav(`/payments/${id}`); }} />}
    </>
  );
}

function NewPayment({ onClose, onCreated }: { onClose: () => void; onCreated: (id: string) => void }) {
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [amount, setAmount] = useState("");
  const [method, setMethod] = useState("UPI");
  const [strategy, setStrategy] = useState("");
  const [scenario, setScenario] = useState("");
  const [key] = useState(newIdempotencyKey); // one key per form instance: a double-click can never create two payments
  const act = useAction();
  const scenarios = useApi<Row>("/simulator/scenarios");

  async function submit(e: FormEvent) {
    e.preventDefault();
    const paise = rupeesToPaise(amount);
    if (paise === null || paise <= 0) return;
    const r = await act.exec(() => api<Row>("/payments", { body: { customer_name: name, customer_email: email, amount_paise: paise, currency: "INR", method, ...(strategy ? { routing_strategy: strategy } : {}), ...(scenario ? { sandbox_scenario: scenario } : {}) }, headers: { "Idempotency-Key": key } }));
    if (r?.payment_id) onCreated(r.payment_id);
  }
  const bad = amount !== "" && rupeesToPaise(amount) === null;
  return (
    <Modal title="New payment (sandbox)" onClose={onClose}>
      <form onSubmit={submit}>
        <ErrorBox message={act.error} />
        <Field label="Customer name"><input className={inputClass} required value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <Field label="Customer email"><input className={inputClass} type="email" required value={email} onChange={(e) => setEmail(e.target.value)} /></Field>
        <Field label="Amount (₹)" hint={bad ? "Use digits with up to two decimals, e.g. 499.50" : undefined}><input className={inputClass} inputMode="decimal" required value={amount} onChange={(e) => setAmount(e.target.value)} /></Field>
        <Field label="Method"><select className={inputClass} value={method} onChange={(e) => setMethod(e.target.value)}>{METHODS.map((m) => <option key={m}>{m}</option>)}</select></Field>
        <Field label="Routing strategy"><select className={inputClass} value={strategy} onChange={(e) => setStrategy(e.target.value)}>{["", "reliability", "speed", "cost", "balanced", "adaptive"].map((s) => <option key={s} value={s}>{s || "Use active policy"}</option>)}</select></Field>
        <Field label="Sandbox scenario" hint="Forces a provider behaviour so you can watch recovery logic.">
          <select className={inputClass} value={scenario} onChange={(e) => setScenario(e.target.value)}><option value="">None</option>{Object.entries(scenarios.data?.scenarios ?? {}).filter(([k]) => k !== "NONE").map(([k, v]) => <option key={k} value={k}>{k} — {String(v)}</option>)}</select>
        </Field>
        <div className="flex justify-end gap-2"><Button type="button" onClick={onClose}>Cancel</Button><Button type="submit" variant="primary" disabled={act.busy || bad}>{act.busy ? "Creating…" : "Create payment"}</Button></div>
        <Notice message={act.notice} />
      </form>
    </Modal>
  );
}
