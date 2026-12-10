# Verification report

Labels: **VERIFIED** = executed here and observed to pass · **UNVERIFIED** = written but not executed here · **BLOCKED** = could not be executed because the environment lacks something.

Environment used to build and test: Linux sandbox, Python 3.13, Node 22, PostgreSQL 16 and Redis running locally, g++/CMake, real C++ binary. **No Docker daemon, no PowerShell, no Anthropic or LangSmith credentials, no browser.**

## Automated suites

| Suite | Result | Label |
|---|---|---|
| C++ engine unit tests | 83 checks, 0 failures | VERIFIED |
| Backend pytest (real PostgreSQL + Redis + C++ binary) | 221 passed, 0 failed | VERIFIED |
| — of which end-to-end scenarios (`tests/test_e2e.py`) | 15 / 15 | VERIFIED |
| — of which real Celery worker + 3 real simulator processes (`tests/test_workers.py`) | 5 / 5 | VERIFIED |
| Frontend: TypeScript `tsc --noEmit` | 0 errors | VERIFIED |
| Frontend: vitest | 23 passed | VERIFIED |
| Frontend: `vite build` | succeeds | VERIFIED |

## Manual / scripted runs

| Check | Label | Notes |
|---|---|---|
| Alembic `upgrade head` on an empty database (0001 → 0002) | VERIFIED | also inside every test run |
| v1 data survives the migration | VERIFIED | `test_migrations.py` |
| Native start-up: 3 provider simulators + `uvicorn app.main:app` + Celery worker + Celery beat | VERIFIED | `/ready` and `/health` OK; a payment created over HTTP reached `SUCCEEDED` via the real worker; monitoring agent and a 30-payment traffic simulation ran; no tracebacks in any log |
| Vite dev server proxying `/api` to the live backend and login through it | VERIFIED | |
| `docker compose config` (syntax and interpolation) | VERIFIED | |
| `docker compose build` / `up`, Dockerfiles (incl. the C++ build stage) | **BLOCKED** (no Docker daemon) | the same commands were run by hand: CMake build + C++ tests, `pip install -r requirements.txt` equivalents (the dev venv), `npm ci`-equivalent install, `vite build` |
| `nginx.conf` | UNVERIFIED | |
| PowerShell scripts in `scripts/` | **BLOCKED** (no PowerShell) | read-through only; they wrap `docker compose`, `cmake`, `pytest`, `npm` |
| Dashboard rendered in a real browser | UNVERIFIED | components are exercised by vitest + jsdom; not visually inspected |
| Claude API calls (`ChatAnthropic`) | **BLOCKED** (no API key) | logic around it is VERIFIED with a scripted chat model: tool loop, iteration cap, invalid JSON fallback, invented-action rejection, compromised-model scenarios |
| LangSmith network export | **BLOCKED** (no key) | redaction hooks and "off by default" are VERIFIED; the upload itself is not |
| Real payment providers | N/A | simulators only, by design |

## What the 15 end-to-end scenarios prove

See README §5 for the list. Notably scenario 5 asserts the provider recorded **exactly one** successful charge after a timeout-after-success, and scenario 14 shows the refund agent pausing at the human gate, ignoring a resume without approval, and completing only after a different user approves.

## Bugs found by verification (and fixed)

1. Simulated providers declined at their configured rates inside "happy path" tests → tests pin success and inject faults explicitly.
2. One-shot fault scenarios re-fired on failover → they now apply to attempt 1 only.
3. A timeout confirmed as "not processed" by a lookup ended `FAILED` → classification overridden when the lookup proves non-execution.
4. `ON CONFLICT` with a partial unique index failed with bound parameters → literal predicate.
5. LangGraph's `CREATE INDEX CONCURRENTLY` blocked forever inside an HTTP request (it waited on that request's own transaction) → checkpoint schema created at start-up.
6. Demo e-mail addresses on `.test` were rejected by the validator → changed to `@demo.example.com`.
7. v1 traffic-simulator routes (`/api/traffic-simulator/*`) were not carried over → compatibility endpoints added and tested.
8. Frontend test helper had unused parameters that failed `tsc` (and would have failed `npm run build`) → fixed.

## Known limitations

* Two behaviours differ from v1 on purpose (refund approval, status name); see `CHANGES_FROM_V1.md`.
* `alembic downgrade` below 0002 is refused (documented in the migration).
* The simulator runs synchronously inside one HTTP request (cap `SIM_MAX_COUNT`, default 5000); very large runs should become a background task.
* Knowledge retrieval is full-text, not semantic.
* Provider simulators keep their records in memory; restarting one loses its history (PayShield's own records are in PostgreSQL), which can surface as reconciliation cases — the intended exercise.
