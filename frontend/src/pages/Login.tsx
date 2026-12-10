import { useState, type FormEvent } from "react";
import { Activity } from "lucide-react";
import { useAuth } from "../auth";
import { ApiError } from "../api/client";
import { Button, ErrorBox, Field, inputClass } from "../components/ui";

export default function Login() {
  const { login } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(email.trim(), password);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not reach the backend");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center p-4">
      <form onSubmit={submit} className="w-full max-w-sm rounded-xl border border-slate-200 bg-white p-6 shadow-sm" aria-label="Sign in">
        <div className="mb-4 flex items-center gap-2"><Activity className="h-6 w-6 text-indigo-600" /><h1 className="text-lg font-semibold">PayShield 2.0</h1></div>
        <ErrorBox message={error} />
        <Field label="Email"><input className={inputClass} type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} /></Field>
        <Field label="Password"><input className={inputClass} type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} /></Field>
        <Button type="submit" variant="primary" className="w-full justify-center" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</Button>
        <p className="mt-3 text-xs text-slate-500">Use the admin account from your .env (BOOTSTRAP_ADMIN_EMAIL / BOOTSTRAP_ADMIN_PASSWORD). In development you can also set SEED_DEMO_USERS=true; see the README.</p>
      </form>
    </div>
  );
}
