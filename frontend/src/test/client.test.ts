import { beforeEach, describe, expect, it, vi } from "vitest";
import { api, ApiError, setUnauthorizedHandler, tokenStore } from "../api/client";
import { mockFetch } from "./helpers";

beforeEach(() => vi.unstubAllGlobals());

describe("api client", () => {
  it("sends the bearer token and JSON body, and drops empty query values", async () => {
    tokenStore.set("abc");
    const calls = mockFetch(() => ({ body: { ok: true } }));
    await api("/payments", { body: { a: 1 }, query: { status: "", limit: 5 } });
    const c = calls[0];
    expect(c.url.search).toBe("?limit=5");
    expect((c.init.headers as Record<string, string>).Authorization).toBe("Bearer abc");
    expect(c.init.method).toBe("POST");
    expect(c.init.body).toBe(JSON.stringify({ a: 1 }));
  });
  it("turns error responses into ApiError with the server's message, never raw objects", async () => {
    mockFetch(() => ({ status: 422, body: { detail: [{ loc: ["body", "amount_paise"], msg: "must be positive" }] } }));
    const err = await api("/payments", { body: {} }).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(422);
    expect(err.message).toBe("amount_paise: must be positive");
  });
  it("clears the session and notifies on 401", async () => {
    tokenStore.set("expired");
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    mockFetch(() => ({ status: 401, body: { detail: "Invalid token" } }));
    await expect(api("/auth/me")).rejects.toThrow("Invalid token");
    expect(tokenStore.get()).toBeNull();
    expect(handler).toHaveBeenCalledOnce();
    setUnauthorizedHandler(null);
  });
  it("handles an empty 204-style response", async () => {
    mockFetch(() => ({ text: "" }));
    expect(await api("/x")).toBeNull();
  });
});
