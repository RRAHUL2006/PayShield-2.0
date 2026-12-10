import { useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import { useAction } from "../hooks";
import { Badge, Button, Card, ErrorBox, inputClass, PageHeader } from "../components/ui";
import type { Row } from "../lib/format";

interface Msg { role: "user" | "assistant"; text: string; meta?: Row }

const SUGGESTIONS = ["How is the system doing?", "Why are payments failing?", "Which provider should I route to?", "What should I do when a provider times out?", "Are there open reconciliation cases?"];

export default function Assistant() {
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [q, setQ] = useState("");
  const act = useAction();
  const end = useRef<HTMLDivElement>(null);

  async function ask(question: string) {
    const text = question.trim();
    if (text.length < 2) return;
    setMsgs((m) => [...m, { role: "user", text }]);
    setQ("");
    const r = await act.exec(() => api<Row>("/assistant/ask", { body: { question: text } }));
    if (r) setMsgs((m) => [...m, { role: "assistant", text: r.answer, meta: r }]);
    setTimeout(() => end.current?.scrollIntoView?.({ behavior: "smooth" }), 0);
  }
  return (
    <>
      <PageHeader title="Ops Assistant" subtitle="Ask in plain English. The assistant can only use a fixed set of read tools and request tools; it cannot approve or execute anything. Data it reads is treated as untrusted text, never as instructions." />
      <Card>
        <div className="mb-3 flex flex-wrap gap-2">{SUGGESTIONS.map((s) => <Button key={s} variant="secondary" disabled={act.busy} onClick={() => ask(s)}>{s}</Button>)}</div>
        <div className="mb-3 max-h-[28rem] min-h-40 space-y-3 overflow-y-auto rounded-lg bg-slate-50 p-3" aria-live="polite">
          {msgs.length === 0 && <p className="text-sm text-slate-500">No messages yet.</p>}
          {msgs.map((m, i) => (
            <div key={i} className={m.role === "user" ? "text-right" : ""}>
              <div className={`inline-block max-w-[85%] whitespace-pre-wrap rounded-xl px-3 py-2 text-left text-sm ${m.role === "user" ? "bg-indigo-600 text-white" : "bg-white ring-1 ring-slate-200"}`}>{m.text}</div>
              {m.meta && <div className="mt-1 flex flex-wrap items-center gap-1 text-xs text-slate-500"><Badge>{m.meta.mode}</Badge>{(m.meta.sources ?? []).map((s: Row, j: number) => <Badge key={j} tone="good">{s.source}</Badge>)}{(m.meta.tool_calls ?? []).length > 0 && <span>tools: {m.meta.tool_calls.map((t: Row) => t.tool + (t.ok ? "" : " (denied)")).join(", ")}</span>}</div>}
            </div>))}
          {act.busy && <p className="text-sm text-slate-500">Thinking…</p>}
          <div ref={end} />
        </div>
        <ErrorBox message={act.error} />
        <form onSubmit={(e: FormEvent) => { e.preventDefault(); ask(q); }} className="flex gap-2">
          <input aria-label="Question" className={inputClass} value={q} maxLength={1000} onChange={(e) => setQ(e.target.value)} placeholder="Ask about a payment (PAY-…), refund (REF-…), providers, failures…" />
          <Button type="submit" variant="primary" disabled={act.busy || q.trim().length < 2}>Ask</Button>
        </form>
      </Card>
    </>
  );
}
