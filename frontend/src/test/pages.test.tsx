import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import App from "../App";
import Approvals from "../pages/Approvals";
import Login from "../pages/Login";
import Payments from "../pages/Payments";
import PaymentDetail from "../pages/PaymentDetail";
import Simulator from "../pages/Simulator";
import { AuthProvider } from "../auth";
import { NAV } from "../components/Layout";
import { StatusBadge } from "../components/ui";
import { tokenStore } from "../api/client";
import { MemoryRouter } from "react-router-dom";
import { render } from "@testing-library/react";
import { me, mockFetch, renderApp } from "./helpers";

beforeEach(() => {
  vi.unstubAllGlobals();
  tokenStore.clear();
});

describe("navigation", () => {
  it("exposes the 14 sidebar pages (the 15th, payment detail, is a drill-down)", () => {
    expect(NAV).toHaveLength(14);
    expect(new Set(NAV.map((n) => n.to)).size).toBe(14);
  });
  it("shows the login screen without a session and the dashboard with one", async () => {
    mockFetch((u) => (u.pathname.endsWith("/auth/me") ? { body: me("ADMIN") } : { body: {} }));
    const { unmount } = render(<MemoryRouter><AuthProvider><App /></AuthProvider></MemoryRouter>);
    expect(await screen.findByRole("form", { name: "Sign in" })).toBeInTheDocument();
    unmount();
    tokenStore.set("t");
    mockFetch((u) => (u.pathname.endsWith("/auth/me") ? { body: me("ADMIN") } : u.pathname.endsWith("/analytics/summary") ? { body: { success_rate: 97.5, total_transactions: 4, successful_payments: 3, failed_payments: 1, daily: [], methods: [], failure_categories: [] } } : { body: [] }));
    render(<MemoryRouter><AuthProvider><App /></AuthProvider></MemoryRouter>);
    expect(await screen.findByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(await screen.findByText("97.5%")).toBeInTheDocument();
  });
});

describe("login", () => {
  it("signs in, stores the token and surfaces server errors", async () => {
    const calls = mockFetch((u, init) => {
      if (u.pathname.endsWith("/auth/login")) {
        const b = JSON.parse(String(init.body));
        return b.password === "right-password" ? { body: { access_token: "tok" } } : { status: 401, body: { detail: "Invalid credentials" } };
      }
      return { body: me("OPERATOR") };
    });
    render(<MemoryRouter><AuthProvider><Login /></AuthProvider></MemoryRouter>);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Email"), "a@b.co");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid credentials");
    expect(tokenStore.get()).toBeNull();
    await user.clear(screen.getByLabelText("Password"));
    await user.type(screen.getByLabelText("Password"), "right-password");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(tokenStore.get()).toBe("tok"));
    expect(calls.filter((c) => c.path === "/auth/login")).toHaveLength(2);
  });
});

describe("status badge", () => {
  it("renders readable text for status codes", () => {
    render(<StatusBadge status="REQUIRES_RECONCILIATION" />);
    expect(screen.getByText("REQUIRES RECONCILIATION")).toBeInTheDocument();
  });
});

const APPROVAL = { id: 1, request_id: "APR-1", kind: "REFUND", entity_id: "REF-1", params: { amount_paise: 5000 }, amount_paise: 5000, status: "PENDING", requested_by: "op@example.com", expires_at: "2030-01-01T00:00:00Z" };

describe("approvals page", () => {
  const setup = (role: string, email: string) => mockFetch((u, init) => {
    if (u.pathname.endsWith("/auth/me")) return { body: me(role, email) };
    if (u.pathname.endsWith("/approvals") && init.method !== "POST") return { body: [APPROVAL] };
    if (u.pathname.includes("/approvals/APR-1/")) return { body: { status: "APPROVED" } };
    return undefined;
  });

  it("lets an approver approve a request made by someone else", async () => {
    const calls = setup("APPROVER", "boss@example.com");
    renderApp(<Approvals />);
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/approvals/APR-1/approve" && c.init.method === "POST")).toBe(true));
    expect(await screen.findByText("APR-1 approved.")).toBeInTheDocument();
  });
  it("hides the buttons from the requester (four-eyes) and from non-approvers", async () => {
    setup("APPROVER", "op@example.com");
    const { unmount } = renderApp(<Approvals />);
    expect(await screen.findByText(/another person must decide/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    unmount();
    setup("OPERATOR", "other@example.com");
    renderApp(<Approvals />);
    expect(await screen.findByText(/Approver role required/)).toBeInTheDocument();
  });
  it("shows server-side refusals instead of pretending success", async () => {
    mockFetch((u, init) => {
      if (u.pathname.endsWith("/auth/me")) return { body: me("APPROVER", "boss@example.com") };
      if (u.pathname.endsWith("/approvals") && init.method !== "POST") return { body: [APPROVAL] };
      return { status: 403, body: { detail: "Amount exceeds your approval limit" } };
    });
    renderApp(<Approvals />);
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Amount exceeds your approval limit");
  });
});

describe("payments", () => {
  it("creates a payment with a single idempotency key and the exact paise amount", async () => {
    const calls = mockFetch((u, init) => {
      if (u.pathname.endsWith("/auth/me")) return { body: me("OPERATOR") };
      if (u.pathname.endsWith("/simulator/scenarios")) return { body: { scenarios: { NONE: "normal", DECLINE_BANK: "bank decline" } } };
      if (u.pathname.endsWith("/payments") && init.method === "POST") return { body: { payment_id: "PAY-NEW1" } };
      if (u.pathname.endsWith("/payments")) return { body: [] };
      return undefined;
    });
    renderApp(
      <Routes><Route path="/" element={<Payments />} /><Route path="/payments/:paymentId" element={<div>detail page</div>} /></Routes>,
    );
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "New payment" }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("Customer name"), "Asha");
    await user.type(within(dialog).getByLabelText("Customer email"), "asha@example.com");
    await user.type(within(dialog).getByLabelText(/Amount/), "499.50");
    await user.click(within(dialog).getByRole("button", { name: "Create payment" }));
    expect(await screen.findByText("detail page")).toBeInTheDocument();
    const post = calls.find((c) => c.path === "/payments" && c.init.method === "POST")!;
    expect(JSON.parse(String(post.init.body)).amount_paise).toBe(49950);
    expect((post.init.headers as Record<string, string>)["Idempotency-Key"]).toMatch(/.{8,}/);
  });
  it("does not offer 'New payment' to viewers", async () => {
    mockFetch((u) => (u.pathname.endsWith("/auth/me") ? { body: me("VIEWER") } : { body: [] }));
    renderApp(<Payments />);
    await screen.findByText("No payments match.");
    expect(screen.queryByRole("button", { name: "New payment" })).toBeNull();
  });
});

describe("payment detail", () => {
  it("warns about unknown outcomes and states that refunds need approval", async () => {
    const calls = mockFetch((u, init) => {
      if (u.pathname.endsWith("/auth/me")) return { body: me("OPERATOR") };
      if (u.pathname.endsWith("/refunds") && init.method === "POST") return { status: 202, body: { refund_id: "REF-9", status: "PENDING_APPROVAL" } };
      if (u.pathname.includes("/payments/PAY-1")) return { body: { payment_id: "PAY-1", status: "SUCCEEDED", amount_paise: 10000, refunded_paise: 0, currency: "INR", method: "UPI", attempts: [], events: [], refunds: [], attempt_count: 1, customer_name: "Asha" } };
      return undefined;
    });
    renderApp(<Routes><Route path="/payments/:paymentId" element={<PaymentDetail />} /></Routes>, { route: "/payments/PAY-1" });
    await userEvent.click(await screen.findByRole("button", { name: "Request refund" }));
    expect(await screen.findByText(/A human approver must approve it before any money moves/)).toBeInTheDocument();
    const post = calls.find((c) => c.path === "/payments/PAY-1/refunds")!;
    expect(JSON.parse(String(post.init.body)).amount_paise).toBe(10000);
  });
  it("explains REQUIRES_RECONCILIATION as 'do not charge again'", async () => {
    mockFetch((u) => {
      if (u.pathname.endsWith("/auth/me")) return { body: me("VIEWER") };
      return { body: { payment_id: "PAY-2", status: "REQUIRES_RECONCILIATION", amount_paise: 100, refunded_paise: 0, currency: "INR", attempts: [], events: [], refunds: [], customer_name: "x" } };
    });
    renderApp(<Routes><Route path="/payments/:paymentId" element={<PaymentDetail />} /></Routes>, { route: "/payments/PAY-2" });
    expect(await screen.findByText(/will never charge again until it knows/)).toBeInTheDocument();
  });
});

describe("simulator", () => {
  it("runs a simulation, renders p95/p99 and offers downloads", async () => {
    const report = { total: 50, succeeded: 45, failed: 5, unresolved: 0, errors: 0, success_rate: 90, retried_payments: 7, total_attempts: 60, throughput_per_second: 12.5,
      latency_ms: { p50: 10, p90: 20, p95: 25, p99: 40, max: 55, avg: 12 }, by_scenario: { NONE: { total: 50, succeeded: 45, failed: 5, success_rate: 90, p95_ms: 25 } }, by_provider: { alpha: { total: 50, succeeded: 45, failed: 5, success_rate: 90, p95_ms: 25 } } };
    const calls = mockFetch((u, init) => {
      if (u.pathname.endsWith("/auth/me")) return { body: me("OPERATOR") };
      if (u.pathname.endsWith("/simulator/scenarios")) return { body: { scenarios: { NONE: "normal" }, default_mix: { NONE: 100 } } };
      if (u.pathname.endsWith("/simulator/run") && init.method === "POST") return { body: { run_id: 3, report } };
      if (u.pathname.endsWith("/simulator/runs")) return { body: [] };
      return undefined;
    });
    renderApp(<Simulator />);
    await userEvent.click(await screen.findByRole("button", { name: "Run simulation" }));
    expect(await screen.findByTestId("stat-p95")).toHaveTextContent("25 ms");
    expect(screen.getByTestId("stat-p99")).toHaveTextContent("40 ms");
    expect(screen.getByRole("button", { name: "Download CSV" })).toBeInTheDocument();
    const post = calls.find((c) => c.path === "/simulator/run")!;
    expect(JSON.parse(String(post.init.body))).toMatchObject({ count: 100, concurrency: 8, scenario_mix: { NONE: 100 } });
  });
});
