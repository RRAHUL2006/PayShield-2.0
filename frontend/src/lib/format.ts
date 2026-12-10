export type Row = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

/** Money is stored as integer paise; display as rupees with Indian digit grouping. */
export function formatPaise(paise: number | null | undefined, currency = "INR"): string {
  if (paise === null || paise === undefined || Number.isNaN(paise)) return "—";
  const sign = paise < 0 ? "-" : "";
  const abs = Math.abs(Math.trunc(paise));
  const major = Math.floor(abs / 100);
  const minor = String(abs % 100).padStart(2, "0");
  const symbol = currency === "INR" ? "₹" : currency === "USD" ? "$" : currency === "EUR" ? "€" : currency + " ";
  const grouped = new Intl.NumberFormat(currency === "INR" ? "en-IN" : "en-US").format(major);
  return `${sign}${symbol}${grouped}.${minor}`;
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms * 10) / 10} ms`;
}

export function pct(v: number | null | undefined): string {
  return v === null || v === undefined ? "—" : `${Math.round(v * 100) / 100}%`;
}

const GOOD = new Set(["SUCCEEDED", "SUCCESS", "COMPLETED", "APPROVED", "PUBLISHED", "DELIVERED", "RESOLVED", "CLOSED", "OK", "ok", "CLOSED_CIRCUIT"]);
const BAD = new Set(["FAILED", "REJECTED", "DEAD", "OPEN", "EXPIRED", "CRITICAL", "ERROR", "DISCARDED"]);
const WARN = new Set(["PENDING", "PENDING_APPROVAL", "PROCESSING", "REQUIRES_RECONCILIATION", "UNKNOWN", "WARNING", "HALF_OPEN", "ESCALATED", "INTERRUPTED", "RUNNING", "EXECUTING", "VALIDATED", "REFUND_PENDING"]);

export type Tone = "good" | "bad" | "warn" | "neutral";

export function toneFor(status: string | null | undefined): Tone {
  if (!status) return "neutral";
  if (status === "OPEN") return "warn"; // an OPEN case needs attention; an OPEN circuit is handled by the providers page
  if (GOOD.has(status)) return "good";
  if (BAD.has(status)) return "bad";
  if (WARN.has(status)) return "warn";
  return "neutral";
}

export function newIdempotencyKey(): string {
  const c = globalThis.crypto as Crypto | undefined;
  return c?.randomUUID ? c.randomUUID() : `ui-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function rupeesToPaise(input: string): number | null {
  const t = input.trim();
  if (!/^\d+(\.\d{1,2})?$/.test(t)) return null;
  const [major, minor = ""] = t.split(".");
  return Number(major) * 100 + Number(minor.padEnd(2, "0"));
}
