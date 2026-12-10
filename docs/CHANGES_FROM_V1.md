# Intentional differences between v1 and v2

v2 is an upgrade, not a rewrite: the v1 contract is preserved wherever it was safe to. These are the places behaviour *deliberately* changed, and why. Nothing was silently removed (see the last section for how each v1 feature maps).

| # | v1 behaviour | v2 behaviour | Why |
|---|---|---|---|
| 1 | Status `SUCCESS` | Status `SUCCEEDED` (C++ core accepts `SUCCESS` as an alias; `GET /payments?status=SUCCESS` still works) | clearer vocabulary, consistent with `FAILED`/`PENDING` |
| 2 | `POST /refunds` executed instantly, full refund only, no provider call | Refund **request** (HTTP 202) → human approval → provider call; partial and multiple refunds | money movement needs a second person; real refunds hit the provider |
| 3 | No authentication; `/api/audit-logs` open to anyone | JWT/API-key auth, RBAC, rate limiting | found by running v1 (see AUDIT_REPORT.md) |
| 4 | Timeout → status lookup → `FAILED` (non-retryable) if the lookup also failed | Timeout + failed lookup → `REQUIRES_RECONCILIATION`, never `FAILED`, never retried until proven safe | an uncertain payment may have been charged |
| 5 | Retry endpoint only scheduled a retry; nothing ran it; retried payments could not succeed (provider cached the first FAILED per payment id) | Automatic retries with backoff, failover to another provider, idempotency key per attempt | v1 retry was broken (reproduced) |
| 6 | Provider metrics in process memory | Observed metrics from `payment_attempts` in PostgreSQL | survive restarts, comparable across workers |
| 7 | Webhook signature header `X-PayShield-Signature` only | Same header kept **plus** `X-PayShield-Signature-V2` (`t=…,v1=…`), event-id and timestamp headers | replay protection without breaking v1 receivers |
| 8 | Webhook worker as an `asyncio` task inside the API process | Celery tasks with leases | survives API restarts; scalable |
| 9 | `/simulate` available on any payment | Sandbox only; forces the provider's answer for a payment that is still waiting | prevents "mark as paid" in production |
| 10 | Traffic simulator crashed on a fresh DB (missing table) | Works; concurrent; scenario mix; p50/p90/p95/p99; CSV/JSON | v1 bug (reproduced) |
| 11 | Schema half in `schema.sql`, half created at app start | Alembic migrations (`0001` = exact v1 schema, `0002` = v2) with v1 data preserved | repeatable, reviewable schema changes; `downgrade` is deliberately refused |
| 12 | Currency symbol mojibake in risk reasons | Fixed | encoding bug |
| 13 | Hard-coded `merchant-admin` actor in audit log | Real actor and role from the authenticated principal | accountability |

## v1 feature → v2 location

| v1 | v2 |
|---|---|
| `/api/payments`, `/api/refunds`, `/api/providers`, `/api/webhooks`, `/api/reconciliation`, `/api/risk`, `/api/analytics`, `/api/assistant/ask`, `/api/traffic-simulator/run` | same paths under `/api` (alias) and `/api/v1` |
| rule-based analytics assistant | `agents/assistant.py` (rules fallback keeps the keyword answers; Claude when configured) |
| 10-view JavaScript dashboard | 15-page TypeScript dashboard |
| 3 placeholder pytest tests | 221 backend tests + 83 C++ checks + 23 frontend tests |

Not carried over: the four stale `main.py.backup*` copies and the Windows `.venv` (see AUDIT_REPORT.md). The original `main.py` is kept for reference as `backend/legacy/main_v1.py` and is not imported.
