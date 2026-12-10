import { useState } from "react";
import { api } from "../api/client";
import { useAction } from "../hooks";
import { useAuth } from "../auth";
import { Button, Card, Empty, ErrorBox, inputClass, Notice, PageHeader } from "../components/ui";
import type { Row } from "../lib/format";

export default function Knowledge() {
  const { can } = useAuth();
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<Row[] | null>(null);
  const act = useAction();
  async function search(e: React.FormEvent) {
    e.preventDefault();
    const r = await act.exec(() => api<Row>("/knowledge/search", { query: { q: q.trim(), limit: 6 } }));
    if (r) setHits(r.results ?? []);
  }
  return (
    <>
      <PageHeader title="Knowledge Base" subtitle="Runbooks the assistant and agents search (PostgreSQL full-text search). Edit the markdown files in backend/knowledge and re-index."
        actions={can("ADMIN") && <Button disabled={act.busy} onClick={() => act.exec(() => api("/knowledge/reindex", { method: "POST" }), "Re-indexed.")}>Re-index</Button>} />
      <ErrorBox message={act.error} /><Notice message={act.notice} />
      <Card>
        <form onSubmit={search} className="mb-3 flex gap-2"><input aria-label="Search runbooks" className={inputClass} value={q} onChange={(e) => setQ(e.target.value)} placeholder="e.g. what to do when a provider times out" /><Button type="submit" variant="primary" disabled={act.busy || q.trim().length < 2}>Search</Button></form>
        {hits === null ? <Empty>Search the runbooks.</Empty> : hits.length === 0 ? <Empty>No matching runbook sections.</Empty> : (
          <ul className="space-y-3">{hits.map((h, i) => <li key={i} className="rounded-lg border border-slate-200 p-3 text-sm"><div className="text-xs text-slate-500">{h.source} › {h.section}</div><p className="mt-1 whitespace-pre-wrap">{h.excerpt}</p></li>)}</ul>)}
      </Card>
    </>
  );
}
