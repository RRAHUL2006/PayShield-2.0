# PayShield 2.0

An event-driven, agentic-AI **payment gateway simulator** built to show how real payment systems stay correct when things go wrong — timeouts, duplicate requests, provider outages, partial refunds — and where AI helps without ever being trusted with money.

> **Payment execution is deterministic. AI is intelligent. Financial authorization is controlled by humans.**

Everything runs in a sandbox with simulated providers; no real money or real payment network is involved.

---

## 1. What is in the box

| Part | Folder | What it does |
|---|---|---|
| C++20 payment core | `cpp-engine/` | The single authority for *which state changes are legal*, amount validation, refund arithmetic and idempotency fingerprints. Has its own unit tests (83 checks). |
| Backend (FastAPI + Celery) | `backend/` | REST API, orchestration, retries, circuit breaker, outbox events, webhooks, reconciliation, refunds with approvals, agents, simulator. |
| Dashboard (React + TypeScript) | `frontend/` | 15 pages on real backend data (Vite, Tailwind, Recharts). |
| Docs | `docs/` | Architecture, API, security, SDE interview guide, audit of v1, change list, verification report. |
| Docker + scripts | `docker-compose.yml`, `Dockerfile.backend`, `scripts/*.ps1` | One-command start on Windows (PowerShell) or anywhere with Docker. |

Services started by Docker Compose: `postgres`, `redis`, `migrate` (runs once), `backend`, `worker`, `beat`, `provider-alpha/beta/gamma`, `frontend`.

---

## 2. Quick start (Windows, PowerShell)

Prerequisite: **Docker Desktop** running.

```powershell
cd PayShield-2.0
.\scripts\setup.ps1     # creates .env with fresh random secrets and prints your admin login
.\scripts\start.ps1     # builds images, starts everything, waits until the API is ready
```

Then open:

* Dashboard — <http://localhost:5173> (sign in with the admin email/password printed by `setup.ps1`)
* API docs (Swagger) — <http://localhost:8000/docs>

Other scripts: `stop.ps1` (add `-Wipe` to delete data), `logs.ps1 worker`, `test.ps1`, `dev-native.ps1` (no Docker), `package.ps1`.

**macOS/Linux:** `cp .env.example .env`, edit the `CHANGE-ME` values, then `docker compose up --build`.

> **Status honesty:** the Docker images and PowerShell scripts could not be executed in the environment where this project was built (no Docker daemon, no PowerShell). The Compose file passes `docker compose config`. See [docs/VERIFICATION.md](docs/VERIFICATION.md) for exactly what was and was not run. If something fails on first start, `docker compose logs migrate backend` is the place to look.

### Try it in 5 minutes

1. **Payments → New payment**: ₹499.50 by UPI → watch it become `SUCCEEDED`; open it to see the timeline and the *routing decision* (why this provider won).
2. New payment with sandbox scenario **TIMEOUT_AFTER_SUCCESS**: the provider charged but the reply was lost. PayShield asks the provider by idempotency key and ends `SUCCEEDED` with exactly **one** charge.
3. **Payment detail → Request refund** → it appears on **Approvals**. Sign in as a *different* user with the APPROVER role to approve (the requester cannot approve their own request).
4. **Traffic Simulator**: 200 payments, 8 concurrent, with failure scenarios mixed in → p50/p95/p99, success rate, CSV/JSON download.
5. **AI Agents → monitoring** or **Ops Assistant → "How is the system doing?"** Without an API key this runs deterministic rules; with a key it uses Claude through the same controlled tools.

### Roles

| Role | Can |
|---|---|
| VIEWER | read everything |
| OPERATOR | create/retry payments, request refunds, propose config changes, run reconciliation/simulator, manage webhooks |
| APPROVER | approve/reject refunds and config changes (up to a per-user amount limit) |
| ADMIN | everything, plus users and API keys |

Production-style accounts come from `BOOTSTRAP_ADMIN_*` in `.env`. For local demos only, `SEED_DEMO_USERS=true` creates `admin|operator|approver|viewer@demo.example.com` (passwords are in `backend/app/services/reference_data.py`; refused when `PAYSHIELD_ENV=production`).

---

## 3. Turning on Claude (optional)

The AI layer works without any key (agents fall back to deterministic rules and say so: look for the **Fallback mode** badge). To use Claude, put these in `.env` and restart the backend:

```
ANTHROPIC_API_KEY=your key
ANTHROPIC_MODEL=the model id you have access to     # read from the environment, never hard-coded
```

LangSmith tracing is separate and also optional (`LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY=…`). Inputs and outputs are redacted (emails, card-like numbers, secrets) before they leave the process.

---

## 4. How a payment works (the 60-second version)

```
POST /payments (Idempotency-Key) ──► validate (C++) ──► VALIDATED ──► Celery worker
        │                                                         │
   same key again → same payment                          pick provider (scored routing + circuit breaker)
                                                                  │
                                       call provider OUTSIDE any DB transaction (key = payment:provider:attempt)
                                                                  │
        ┌──────────────── success ─────────────┬──── clear decline ────┬──── timeout / network loss ────┐
     SUCCEEDED                            FAILED (final)         ask provider "what happened to key K?"
                                      or PENDING (retry,            ├─ it charged  → SUCCEEDED
                                      backoff, other provider)      ├─ it didn't   → retry safely
                                                                    └─ can't tell → REQUIRES_RECONCILIATION
                                                                       (never charged again until proven safe)
```

Every state change and its event are written in **one database transaction** (transactional outbox); a relay publishes events at-least-once, consumers de-duplicate, and failing items end in a dead-letter queue a person can replay.

More: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## 5. Testing

| Suite | Count | Command |
|---|---|---|
| C++ engine | 83 checks | `cmake -S cpp-engine -B build && cmake --build build && ./build/payshield-tests` |
| Backend (real PostgreSQL + Redis + real C++ binary) | 221 tests incl. 15 end-to-end scenarios | `cd backend && pytest tests` |
| Frontend | 23 tests + type-check + production build | `cd frontend && npm test && npm run build` |

Backend tests need PostgreSQL and Redis: set `TEST_DATABASE_ADMIN_URL` (a superuser URL; each run creates and drops its own database) and `TEST_REDIS_URL`. `scripts/test.ps1` starts throw-away containers for you.

The 15 end-to-end scenarios (`backend/tests/test_e2e.py`): happy path · idempotent create · transient error + retry · final decline not retried · timeout after provider success (no double charge) · lost request confirmed by lookup · provider outage → circuit opens → failover · refund needs a different human · partial + multiple refunds + over-refund refused · approver limit + rejection · webhook signature/failure/dead-letter/replay · reconciliation mismatch resolved by a human · routing change only after approval · refund agent pauses for a human and resumes · assistant ignores injected instructions + simulator report download.

---

## 6. Project layout

```
cpp-engine/include/payshield/   state.hpp validation.hpp refund.hpp idempotency.hpp json.hpp
backend/app/
  api/         HTTP routers (payments, refunds, providers, webhooks, ops, agents, simulator, system, auth)
  services/    orchestrator, routing, circuit_breaker, failures, events (outbox), webhooks, refunds, approvals,
               reconciliation, risk, analytics, dlq, config_changes, traffic_sim, locks
  agents/      tools (controlled), safety (injection defence), graphs (7 LangGraph agents), runner, assistant, kb, llm, observability
  workers/     celery_app (schedule), tasks
  models.py engine.py providers.py provider_sim_core.py security.py config.py …
backend/alembic/versions/       0001 v1 baseline, 0002 v2 schema
backend/knowledge/              7 runbooks the assistant can search
frontend/src/pages/             15 pages
```

---

## 7. Configuration

Everything is an environment variable; see [`.env.example`](.env.example) (every variable is commented). Secrets are never in code; `.env` is git-ignored; the app refuses to start in production with a weak `JWT_SECRET` or demo users enabled.

---

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `docker compose` complains `POSTGRES_PASSWORD` is not set | run `.\scripts\setup.ps1` (or copy `.env.example` to `.env` and fill it in) |
| Dashboard login says invalid credentials | use the admin email/password from `.env` (`BOOTSTRAP_ADMIN_*`) |
| Payments stay `VALIDATED` | the `worker`/`beat` containers are not running: `docker compose ps`, `docker compose logs worker` |
| Port already in use | change the left side of `ports:` in `docker-compose.yml` |
| Agents show "Fallback mode" | expected without `ANTHROPIC_API_KEY`/`ANTHROPIC_MODEL` |
| A payment is `REQUIRES RECONCILIATION` | by design: the provider's outcome is unknown. It resolves automatically by lookup; otherwise a human decides (Reconciliation page) |

---

## 9. For software-engineering interviews

Read [docs/SDE_INTERVIEW_GUIDE.md](docs/SDE_INTERVIEW_GUIDE.md): the 15 concepts this project demonstrates (idempotency, state machines, transactional outbox, circuit breaker, exactly-once illusions, 3-phase orchestration, four-eyes control, prompt-injection defence …), each with *where it lives in the code*, *which test proves it*, and the questions interviewers ask.

Suggested 2-minute pitch: *"PayShield is a payment gateway where the money path is deterministic and tested against real Postgres — idempotent create, a C++ state machine, provider calls outside DB transactions, and a rule that an uncertain payment is never charged twice. AI agents sit beside that path: they read through allow-listed tools, can only create requests, and every refund still needs a different human to approve it."*

---

## 10. Honest limits

* Providers are simulators; there is no real card network, PCI scope, KYC or settlement file format.
* Retrieval uses PostgreSQL full-text search (no vector database: `postgres:16-alpine` has no pgvector). Fine for 7 runbooks; swap in embeddings for a large corpus.
* Claude and LangSmith paths were tested with scripted fakes only (no credentials were available when this was built).
* Single-region, single-database design; see "Scaling" in the architecture doc for what would change.
