import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, type RequestOptions } from "./api/client";

export interface Loaded<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
}

/** Fetch on mount and whenever the path/query change; optional polling. Stale responses are ignored. */
export function useApi<T>(path: string | null, query?: RequestOptions["query"], pollMs = 0): Loaded<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(path !== null);
  const seq = useRef(0);
  const key = JSON.stringify([path, query]);

  const run = useCallback(() => {
    if (path === null) return;
    const mine = ++seq.current;
    api<T>(path, { query })
      .then((d) => mine === seq.current && (setData(d), setError(null)))
      .catch((e) => mine === seq.current && setError(e instanceof ApiError ? e.message : "Could not reach the backend"))
      .finally(() => mine === seq.current && setLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  useEffect(() => {
    setLoading(true);
    run();
    if (!pollMs) return;
    const t = setInterval(run, pollMs);
    return () => clearInterval(t);
  }, [run, pollMs]);

  return { data, error, loading, reload: run };
}

/** Wrap a mutation: tracks busy/error state and returns the result (or null on failure). */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const exec = useCallback(async <T,>(fn: () => Promise<T>, success?: string): Promise<T | null> => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const r = await fn();
      if (success) setNotice(success);
      return r;
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Something went wrong");
      return null;
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, error, notice, exec, clear: () => (setError(null), setNotice(null)) };
}
