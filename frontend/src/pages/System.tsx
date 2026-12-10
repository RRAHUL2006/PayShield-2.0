import { useState } from "react";
import { api } from "../api/client";
import { useAction, useApi } from "../hooks";
import { useAuth } from "../auth";
import { Badge, Button, Card, ErrorBox, Field, inputClass, Json, Loadable, Notice, PageHeader, StatusBadge, Table } from "../components/ui";
import { formatDate, type Row } from "../lib/format";

export default function System() {
  const { can } = useAuth();
  const health = useApi<Row>("/health", undefined, 10000);
  const settings = useApi<Row>("/settings");
  const users = useApi<Row[]>(can("ADMIN") ? "/users" : null);
  const keys = useApi<Row[]>(can("ADMIN") ? "/auth/api-keys" : null);
  const act = useAction();
  const [newKey, setNewKey] = useState<string | null>(null);
  const [keyName, setKeyName] = useState("");
  const [u, setU] = useState({ email: "", full_name: "", password: "", role: "VIEWER", limit: "" });

  return (
    <>
      <PageHeader title="System Health" subtitle="Dependencies, effective settings, and (for admins) users and API keys." />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      <Loadable loading={health.loading} error={health.error} data={health.data}>
        {health.data && <div className="grid gap-4 md:grid-cols-2">
          <Card title="Services" actions={<StatusBadge status={health.data.status} />}>
            <ul className="space-y-1 text-sm">{Object.entries(health.data.services ?? {}).map(([k, v]) => <li key={k} className="flex justify-between"><span>{k}</span><StatusBadge status={String(v)} /></li>)}</ul>
            <h3 className="mb-1 mt-3 text-xs font-semibold uppercase text-slate-500">Providers</h3>
            <ul className="space-y-1 text-sm">{Object.entries(health.data.providers ?? {}).map(([k, v]) => <li key={k} className="flex justify-between"><span>{k}</span><StatusBadge status={String(v)} /></li>)}</ul>
            <p className="mt-3 text-xs text-slate-500">Version {health.data.version} · up {health.data.uptime_seconds}s</p>
          </Card>
          <Card title="Effective settings"><Loadable loading={settings.loading} error={settings.error} data={settings.data}><Json value={settings.data} /></Loadable></Card>
        </div>}
      </Loadable>
      {can("ADMIN") && (
        <div className="mt-4 grid gap-4 lg:grid-cols-2">
          <Card title="Users">
            <Table rows={users.data} columns={[{ header: "Email", cell: (r) => r.email }, { header: "Role", cell: (r) => <Badge>{r.role}</Badge> }, { header: "Limit (paise)", cell: (r) => r.approval_limit_paise ?? "—" }, { header: "Active", cell: (r) => (r.is_active ? "yes" : "no") },
              { header: "", cell: (r) => r.is_active ? <Button onClick={async () => { if (await act.exec(() => api(`/users/${r.id}/deactivate`, { method: "POST" }), "User deactivated.")) users.reload(); }}>Deactivate</Button> : null }]} />
            <form className="mt-3 grid grid-cols-2 gap-2 border-t border-slate-100 pt-3" onSubmit={async (e) => { e.preventDefault(); if (await act.exec(() => api("/users", { body: { email: u.email, full_name: u.full_name, password: u.password, role: u.role, ...(u.limit ? { approval_limit_paise: Number(u.limit) } : {}) } }), "User created.")) { setU({ email: "", full_name: "", password: "", role: "VIEWER", limit: "" }); users.reload(); } }}>
              <Field label="Email"><input className={inputClass} type="email" required value={u.email} onChange={(e) => setU({ ...u, email: e.target.value })} /></Field>
              <Field label="Full name"><input className={inputClass} required value={u.full_name} onChange={(e) => setU({ ...u, full_name: e.target.value })} /></Field>
              <Field label="Password (min 10 chars)"><input className={inputClass} type="password" minLength={10} required value={u.password} onChange={(e) => setU({ ...u, password: e.target.value })} /></Field>
              <Field label="Role"><select className={inputClass} value={u.role} onChange={(e) => setU({ ...u, role: e.target.value })}>{["VIEWER", "OPERATOR", "APPROVER", "ADMIN"].map((r) => <option key={r}>{r}</option>)}</select></Field>
              <Field label="Approval limit (paise)"><input className={inputClass} inputMode="numeric" value={u.limit} onChange={(e) => setU({ ...u, limit: e.target.value.replace(/\D/g, "") })} /></Field>
              <Button type="submit" variant="primary" disabled={act.busy} className="mb-3 self-end">Add user</Button>
            </form>
          </Card>
          <Card title="API keys">
            {newKey && <div role="alert" className="mb-3 rounded-lg border border-amber-300 bg-amber-50 p-2 text-sm">New key (shown once): <code className="break-all font-mono">{newKey}</code></div>}
            <Table rows={keys.data} empty="No API keys." columns={[{ header: "Name", cell: (r) => r.name }, { header: "Prefix", cell: (r) => <span className="font-mono text-xs">{r.prefix}</span> }, { header: "Role", cell: (r) => r.role }, { header: "Last used", cell: (r) => formatDate(r.last_used_at) },
              { header: "", cell: (r) => r.is_active ? <Button variant="danger" onClick={async () => { if (await act.exec(() => api(`/auth/api-keys/${r.id}`, { method: "DELETE" }), "Key revoked.")) keys.reload(); }}>Revoke</Button> : <span className="text-xs text-slate-500">revoked</span> }]} />
            <form className="mt-3 flex items-end gap-2 border-t border-slate-100 pt-3" onSubmit={async (e) => { e.preventDefault(); const r = await act.exec(() => api<Row>("/auth/api-keys", { body: { name: keyName, role: "VIEWER" } })); if (r) { setNewKey(r.api_key ?? r.key ?? null); setKeyName(""); keys.reload(); } }}>
              <Field label="New read-only key name"><input className={inputClass} required value={keyName} onChange={(e) => setKeyName(e.target.value)} /></Field>
              <Button type="submit" disabled={act.busy} className="mb-3">Create key</Button>
            </form>
          </Card>
        </div>)}
    </>
  );
}
