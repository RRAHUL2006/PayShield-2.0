# PayShield — Source-Code Audit (v1 "Phase 4" → 2.0)

Audited artifact: `PayShield.zip` → `PayShield/PayShield_Phase_4_Complete/` (4,197 files, of which ~4,100 are a
Windows `.venv` that must not be shipped). Every claim below was checked against the code; the items marked
**[RAN]** were additionally reproduced by running the original v1 backend against a fresh PostgreSQL 16.

## 1. Existing folder structure

```
PayShield_Phase_4_Complete/
├── backend/app/main.py (1,064 lines, one monolith) + provider_simulator.py (38 lines)
├── backend/app/main.py.backup, .phase4-backup, .phase4_0_backup, main_phase43_backup.py  (4 stale copies)
├── backend/tests/test_core_contract.py (16 lines)
├── cpp-engine/src/payment_core.cpp (45 lines) + CMakeLists.txt (5 lines)
├── database/schema.sql (payments, refunds) + migrations/001,002 (raw SQL)
├── frontend/src/App.jsx (404 dense lines, 46 KB) + style.css + main.jsx   (JavaScript, no tests)
├── docker-compose.yml (postgres, redis, backend, 3 provider simulators, frontend)
├── docs/ (phase guides), README.md, .env.example (3 lines)
└── .venv/  (Windows virtualenv, ~4,100 files)        <-- should never be in a source ZIP
```

## 2. Existing architecture

Browser → nginx → FastAPI (`main.py`, psycopg3, raw SQL) → PostgreSQL. A C++20 CLI (`payment-core`) is spawned
with `subprocess` for amount validation and state-transition checks. Three FastAPI "provider simulators" hold
their charge records and metrics **in process memory**. Redis is used only to write a 5-minute payment cache
that is never read. A webhook delivery loop runs as an `asyncio` task inside the API process.

## 3–5. Features: implemented / partial / not implemented (verified against code)

| Feature | v1 status | Evidence |
|---|---|---|
| Create payment + idempotency key | **Implemented** | fingerprint + `ON CONFLICT`, 409 on mismatch (`create_payment`) |
| C++ validate / transition / retry checks | **Implemented, minimal** | 3 pure functions; 4 states only (PENDING/SUCCESS/FAILED/REFUNDED) |
| Multiple simulated providers | **Implemented** | alpha/beta/gamma, metrics in memory (lost on restart) |
| Routing strategies | **Partial** | balanced/reliability/speed/cost; reads provider self-reported metrics, ignores currency/method support, no circuit breaker, no adaptive mode; score expression duplicated inline |
| Provider timeout handling | **Partial** | does a status lookup (good) but marks payment `FAILED` with non-retryable code when lookup also fails — i.e. declares failure for an *uncertain* payment |
| Retry | **Partial / broken** | scheduling endpoint only; max 3 hard-coded; no backoff; no automatic execution. **[RAN] a retried payment can never succeed** — the provider caches the first FAILED result per `payment_id` and replays it |
| Refund | **Partial** | full refund only (`amount != row.amount → 422`), instant, no approval, no provider call, no partial/multiple refunds |
| Webhooks | **Implemented, basic** | HMAC body signature, SSRF check, retry with backoff, 5 attempts then `FAILED`; no event subscriptions, no DLQ, no replay protection, worker lives in API process, deliveries stuck in `PROCESSING` forever if the process dies mid-delivery |
| Reconciliation | **Partial** | manual CSV upload only; compares amount+status; no provider API pull, no cases, no auto-resolution, no scheduling |
| Risk scoring | **Implemented** | rule-based; source file contains mojibake (`â‚¹`) in reason strings |
| Audit log | **Implemented** | append-only table; actor hard-coded to `merchant-admin` |
| Analytics assistant | **Implemented (rule-based)** | keyword matching, 5 answer shapes, no LLM |
| Traffic simulator | **Broken on fresh DB** | **[RAN] `POST /api/traffic-simulator/run` → HTTP 500**: table `traffic_simulation_runs` is created only in the *backup* files, not in the live `main.py` or any SQL file. Max 100 txns, sequential, no concurrency/latency percentiles |
| Dashboard | **Implemented** | 1 JS file, ~10 views; no TypeScript, no charts library, no tests |
| Auth / RBAC / rate-limit | **Absent** | **[RAN] `GET /api/audit-logs` → 200 with no credentials**; all endpoints open |
| DB migrations | **Absent** (tool) | schema is half in `schema.sql`, half in `ensure_phase*_schema()` at app start; `migrations/` duplicates two of those and omits phase 3 |
| Celery / background workers | **Absent** | |
| LangChain/LangGraph/Claude/LangSmith | **Absent** | |
| Tests | **Effectively none** | the 3 pytest tests assert `1 > 0` and set membership of literals — they import no application code. No C++ tests, no frontend tests |
| README | **Stale** | says "Current delivery: Phase 1" and "full-refund sandbox" while code is Phase 4 |

## 6. Manual operations that become automated in 2.0

Picking a provider; calling `/simulate` to push a payment to a final state; scheduling then manually executing
retries; manually retrying failed webhooks; uploading CSVs to reconcile; running risk assessment by button;
approving nothing (refunds had no gate).

## 7. Bugs and architectural weaknesses

1. Traffic simulator 500s on a fresh database (missing table) **[RAN]**.
2. Retry can never succeed against the simulator (cached FAILED per payment id) **[RAN]**.
3. Uncertain provider outcome is recorded as `FAILED` (can lead to double charge if the customer re-pays).
4. Two concurrent `/simulate` calls can both reach the provider before the row-level transition guard rejects the second.
5. Webhook rows stuck in `PROCESSING` after a crash; no lease/visibility timeout.
6. Provider metrics live in simulator memory → routing decisions reset on restart and cannot be audited.
7. `main.py` is a 1,064-line monolith mixing HTTP, SQL, business rules and background loops; four stale backup copies sit in the package.
8. `.venv`, `__pycache__` and backups are inside the ZIP.
9. Redis cache is write-only (dead code).

## 8. Security concerns

No authentication or authorisation on any endpoint, including audit logs, webhook management, refunds, reconciliation
import; actor identity is a constant; DB password and webhook behaviour hard-coded in `docker-compose.yml`;
PostgreSQL (5432) and Redis (6379) published on all host interfaces; `.env.example` does not match the variables
the compose file actually uses; webhook signature has no timestamp (replayable); no rate limiting; error details
(`str(exc)`) returned to clients; CSV import reads an unbounded body into memory.

## 9. Database improvements needed

Single migration tool; payment attempts table; provider/metrics/circuit state tables; state values for the full
lifecycle; `provider_reference` on payments; version column for optimistic locking; refund lifecycle columns +
refund attempts; approvals; outbox + consumer-dedupe tables; DLQ; reconciliation cases; users/API keys;
agent execution records; knowledge base; indexes on hot filters; CHECK constraints tying `SUCCEEDED` to a provider reference.

## 10. Missing test coverage

Everything. No test exercises a real code path of the application.

## 11. Modules preserved (behaviour kept, re-homed in the new structure)

C++ `validate` / `transition` / `retry` CLI contract (extended, legacy `SUCCESS` alias accepted) · provider
simulator HTTP contract (`/health /profile /charges /charges/{id}`, extended) · payment idempotency
(`Idempotency-Key`, fingerprint, 409) · timeout → status-lookup idea · failure-code catalogue · webhook HMAC +
SSRF validation + exponential backoff · CSV reconciliation import · risk scoring rules · audit log ·
rule-based assistant (kept as the offline fallback when Claude is unavailable) · CSV export · dashboard visual
design tokens (`legacy-style.css`) · all legacy `/api/...` URLs (served as aliases of `/api/v1/...`).
The original `main.py` is kept verbatim at `backend/legacy/main_v1.py` for reference (not imported).

## 12. Modules modified

`payment_core.cpp` (split into headers + sources, many commands) · `provider_simulator.py` (records amount,
currency, scenarios, refunds, statement listing, persistent-ish state) · `schema.sql` (superseded by Alembic baseline
`0001`) · `docker-compose.yml`, both Dockerfiles, `.env.example`, README, docs.

## 13. New modules

`app/models.py`, `app/services/{payments,routing,circuit_breaker,recovery,events,webhooks,reconciliation,refunds,approvals,analytics,simulator,policy}.py`,
`app/providers.py`, `app/security.py`, `app/agents/*` (LangGraph), `app/workers/*` (Celery), `alembic/*`,
C++ tests, backend test-suite, TypeScript dashboard, PowerShell scripts, knowledge base.

## Data-compatibility note

v1 status `SUCCESS` becomes `SUCCEEDED` in 2.0 (the requested lifecycle vocabulary). Alembic migration `0002`
converts existing rows and backfills `provider_reference` for legacy rows; the C++ engine and the legacy API accept
`SUCCESS` as an alias on input. A migration test seeds a v1 database and proves the data survives.
