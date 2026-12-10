# PayShield 2.0 — Architecture

## 1. The one rule

**Payment execution is deterministic. AI is intelligent. Financial authorization is controlled by humans.**

The system is split so that this is structurally true, not just a promise:

```
                        ┌──────────────────────────────  humans  ──────────────────────────────┐
                        │  approve / reject refunds & config changes (four-eyes, role, limit)    │
                        └───────────────▲───────────────────────────────────▲───────────────────┘
                                        │ requests                          │ decisions
┌──────────────┐   advice only   ┌──────┴────────┐                  ┌───────┴──────────┐
│ AI agents &  │ ───────────────►│  controlled   │                  │ Dashboard (React)│
│ ops assistant│  (allow-listed  │  tool layer   │                  └───────┬──────────┘
│ (Claude or   │   read tools +  │ (permissions, │                          │ REST
│  rules)      │   request tools)│  validation,  │                  ┌───────▼──────────┐
└──────────────┘                 │  audit)       │ ───────────────► │  FastAPI backend │
                                 └───────────────┘                  └───────┬──────────┘
                                                                            │
        deterministic money path ───────────────────────────────────────────┤
        ┌───────────────────────────────────────────────────────────────────▼──────────┐
        │ orchestrator (3-phase) → C++ state machine → routing + circuit breaker →       │
        │ provider adapter (idempotent key) → outcome classification → outbox events      │
        └───────────────┬───────────────────────────────┬───────────────────────────────┘
                        │ PostgreSQL (source of truth)   │ Redis (broker, rate limit)
                 Celery worker + beat: outbox relay, webhooks, recovery, reconciliation, approvals expiry
```

There is **no tool** an agent can call that approves, executes, settles or marks a payment/refund (asserted in `tests/test_agents.py::test_tools_have_no_approve_or_execute`).

## 2. Components

| Component | Responsibility | Where |
|---|---|---|
| C++ core | legal state transitions, amount validation, refund arithmetic, idempotency fingerprint. Called as a subprocess (`payment-core`) | `cpp-engine/` · `backend/app/engine.py` |
| Orchestrator | create → prepare attempt → call provider → record outcome; retry/failover; unknown-outcome handling; stale recovery | `services/orchestrator.py` |
| Failure classifier | 8 failure classes → retryable / certainty / next action | `services/failures.py` |
| Routing | scored provider ranking (reliability, speed, cost, balanced, adaptive), filters by currency/method, Bayesian smoothing | `services/routing.py` |
| Circuit breaker | per-provider CLOSED → OPEN → HALF_OPEN in PostgreSQL (shared by all workers) | `services/circuit_breaker.py` |
| Events | transactional outbox, relay with `FOR UPDATE SKIP LOCKED` + leases, consumer de-duplication, dead-letter queue | `services/events.py`, `dlq.py` |
| Webhooks | subscriptions, HMAC signatures (legacy + timestamped V2), SSRF guard, leased delivery, backoff, DEAD, replay | `services/webhooks.py` |
| Refunds + approvals | partial/multiple refunds, reserved-amount accounting, four-eyes approvals, expiry, 3-phase execution | `services/refunds.py`, `approvals.py` |
| Reconciliation | compare provider records to ours; auto-resolve only safe cases; open cases otherwise | `services/reconciliation.py` |
| Risk / analytics | deterministic rules and aggregate queries | `services/risk.py`, `analytics.py` |
| Agents | 7 LangGraph graphs + ops assistant | `agents/` |
| Simulator | concurrent sandbox traffic with injected faults, latency percentiles | `services/traffic_sim.py` |

## 3. Payment state machine (authoritative copy lives in `cpp-engine/include/payshield/state.hpp`)

```
CREATED ─► VALIDATED ─► PROCESSING ─► SUCCEEDED ─► REFUND_PENDING ─► PARTIALLY_REFUNDED ─► REFUNDED
   │           │           │  │  └──► PENDING (retry scheduled) ─┐        ▲                      (terminal)
   └──► FAILED ◄───────────┘  │                                  └─► PROCESSING
                              └──► REQUIRES_RECONCILIATION ─► SUCCEEDED | FAILED | PENDING
FAILED ─► PENDING | PROCESSING   (retry)
```

Anything not listed is rejected, including self-transitions. v1's `SUCCESS` is `SUCCEEDED` in v2 (the C++ core accepts the old name as an alias; the API accepts `?status=SUCCESS`).

## 4. Three-phase orchestration (why provider calls never hold a DB transaction)

1. **Prepare** (short transaction, row lock): check state, pick provider, create the attempt row with idempotency key `payment_id:provider:attempt_n`, move to `PROCESSING`, commit.
2. **Call provider** (no transaction): network I/O can take seconds; holding locks here would stall every other worker.
3. **Record** (short transaction): classify the outcome, apply the state transition, write the outbox event and audit entry **atomically**.

If a worker dies between 1 and 3 the payment sits in `PROCESSING`; `recover_stale` moves it to `REQUIRES_RECONCILIATION` (never to `FAILED`), then the status lookup decides.

## 5. Unknown outcomes — the central safety property

A timeout means *we don't know*, not *it failed*. The rules, each covered by tests in `tests/test_orchestration.py`:

* Ask the provider for its record by idempotency key (authoritative lookup).
* Provider says it charged → `SUCCEEDED` (one charge). Says it never saw it → retryable (`test_timeout_not_processed_is_confirmed_then_failed_over`).
* Lookup unavailable → **hold** in `REQUIRES_RECONCILIATION` with backoff; never retry (`test_timeout_with_lookup_down_holds_payment_and_never_retries`).
* A provider that is neither idempotent nor authoritative can only reach a final answer through reconciliation or a human; after `UNKNOWN_RESOLUTION_MAX_ATTEMPTS` it goes to the DLQ (`test_non_authoritative_non_idempotent_provider_stays_uncertain_then_dead_letters`).
* Idempotent providers may be re-sent the same key; they replay the original result instead of charging again.

## 6. Events (transactional outbox)

State changes insert an `outbox_events` row in the same transaction. A relay (Celery beat, every 5 s) claims due rows with `FOR UPDATE SKIP LOCKED` and a lease, dispatches to consumers (webhook fan-out, risk, reconciliation escalation), records `processed_events (event_id, consumer)` to de-duplicate, and retries with backoff. After `OUTBOX_MAX_ATTEMPTS` the row is `DEAD` and a `dead_letter_queue` entry opens. Delivery is **at-least-once**; consumers are idempotent, which yields effectively-once behaviour. `WEBHOOK_DELIVERY_FAILED`, circuit events etc. are *internal only* and never fan out to webhooks (no feedback loop).

## 7. Refunds

`request_refund` locks the payment row, asks the C++ core to check the arithmetic, sums every amount that still *reserves* money (`PENDING_APPROVAL`, `APPROVED`, `EXECUTING`, `COMPLETED`, `UNKNOWN`) and creates an `ApprovalRequest` bound to a hash of the exact parameters. `approvals.decide` locks the request row, enforces: status still pending, not expired, requester ≠ reviewer (four-eyes), role, and the reviewer's per-user amount limit. Only then does `execute_refund` run (3-phase, provider-idempotent). An `UNKNOWN` refund stays reserved and opens a reconciliation case. A database CHECK also rejects refund totals above the payment amount, as a last line of defence.

## 8. Agents

Each of the 7 agents is a LangGraph `StateGraph`: **gather** (deterministic tool calls) → **analyze** (Claude if configured, otherwise rules) → **act** (optional, request-only) → **finalize**. LLM output must be JSON, is validated against an allow-list of actions, and any identifier the model "invents" is dropped. The refund agent adds `interrupt()` before the human gate with a **PostgreSQL checkpointer**; on resume it ignores anything the caller sends and re-reads the approval decision from the database. Checkpoint tables are created at API start-up (a `CREATE INDEX CONCURRENTLY` inside a request would wait on that request's own transaction — found by the end-to-end tests).

The ops assistant runs a bounded tool loop (`AGENT_MAX_ITERATIONS`), calling only the 14 registered tools through one choke point that checks permission, validates arguments, sanitises results and writes an audit row. See [SECURITY.md](SECURITY.md).

## 9. Background jobs (Celery + Beat)

| Task | Period | Purpose |
|---|---|---|
| relay-outbox | 5 s | publish events |
| deliver-webhooks | 5 s | send due deliveries |
| recover-stale | 60 s | re-drive lost VALIDATED/PENDING payments, park stale PROCESSING |
| expire-approvals | 60 s | expire old approval requests, release reserved amounts |
| resolve-unknown-refunds | 120 s | look up UNKNOWN refunds |
| reconcile-providers | hourly | pull each provider's records and compare |
| assess-risk | 15 min | rule-based risk scoring |

Periodic tasks take a database-backed lock (`job_locks`) so two beats or overlapping runs cannot double-run. Workers use `acks_late`, `reject_on_worker_lost`, prefetch 1 and a long visibility timeout so a killed worker's task is redelivered, which is safe because every step is idempotent.

## 10. Data model highlights

PostgreSQL 16, Alembic migrations (`0001` v1 baseline, `0002` v2). Notable constraints: partial unique indexes (one open reconciliation case per payment/type), `CHECK` on refund totals, generated `tsvector` for knowledge search, JSONB evidence snapshots, `ON CONFLICT` upserts for idempotency. The v1→v2 migration preserves existing v1 rows (`tests/test_migrations.py`).

## 11. Scaling (what would change)

* Workers scale horizontally already (leases + `SKIP LOCKED`); API is stateless.
* Move the outbox relay to logical decoding / Debezium + Kafka when throughput needs it; consumers stay unchanged because they are idempotent.
* Partition `payment_events`, `audit_logs` and `outbox_events` by month; archive published events.
* Read replicas for analytics; keep all money-path reads on the primary.
* Replace the subprocess call to the C++ core with a persistent process or a linked library if per-call latency matters (current cost is dominated by process spawn, not logic).
