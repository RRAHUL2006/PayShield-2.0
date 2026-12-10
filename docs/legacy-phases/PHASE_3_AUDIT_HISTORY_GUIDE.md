# PayShield Phase 3 – Audit History

## What was added
- Additive PostgreSQL `audit_logs` table. Existing payment, reconciliation, risk, webhook, and retry tables are not dropped or reset.
- `GET /api/audit-logs?limit=100` returns the newest audit events (limit 1–500).
- Audit events are written for payment creation, payment status changes, refunds, retry scheduling, webhook registration, provider statement imports, and risk assessment runs.
- Reconciliation & Risk now includes an Audit history table with time, actor, action, entity, reference, and event details.

## Actor identity limitation
This project is a local sandbox without authenticated user sessions. The actor is therefore recorded as `merchant-admin` (a demo actor), not a verified human identity. Do not describe this as production-grade user attribution.

## Apply
1. Stop the current Compose process with Ctrl+C.
2. Extract this ZIP and copy the contents of its `MINI-PAYMENT-GATEWAY` folder over the existing project folder.
3. Do not delete Docker volumes and do not run `docker compose down -v`.
4. From the project folder run `docker compose up --build`.
5. Open http://localhost:5173, choose Reconciliation & Risk, then scroll below the reconciliation report to Audit history.
6. Click Refresh if necessary.

## Verify
- API: http://localhost:8000/api/audit-logs
- Expected: JSON array of recent actions. After importing statements and running risk assessment, events named `RECONCILIATION_IMPORTED` and `RISK_ASSESSMENT_COMPLETED` should appear.
- Frontend build was not run in this packaging environment because frontend dependencies (`vite`) are not installed locally. Docker's frontend build will install dependencies from package-lock and is the required verification on the user's machine.
