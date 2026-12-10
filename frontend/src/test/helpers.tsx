import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { ReactElement } from "react";
import { vi } from "vitest";
import { AuthProvider } from "../auth";
import { tokenStore } from "../api/client";

export type Handler = (url: URL, init: RequestInit) => { status?: number; body?: unknown; text?: string } | undefined;

/** Replace fetch with a router of canned responses; records every call so tests can assert on requests. */
export function mockFetch(handler: Handler) {
  const calls: { url: URL; init: RequestInit; path: string }[] = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = new URL(String(input), "http://localhost");
    calls.push({ url, init, path: url.pathname.replace("/api/v1", "") });
    const r = handler(url, init) ?? { status: 404, body: { detail: "not mocked: " + url.pathname } };
    const text = r.text ?? JSON.stringify(r.body ?? {});
    return new Response(text, { status: r.status ?? 200, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fn);
  return calls;
}

export function renderApp(ui: ReactElement, { route = "/" }: { route?: string } = {}) {
  tokenStore.set("test-token");
  return render(
    <MemoryRouter initialEntries={[route]}>
      <AuthProvider>{ui}</AuthProvider>
    </MemoryRouter>,
  );
}

export const me = (role: string, email = "me@example.com") => ({ email, role, approval_limit_paise: null });
