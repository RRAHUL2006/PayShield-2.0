# PayShield Phase 3 – Reconciliation & Risk Intelligence

## What is new

### 1. Provider statement import
Upload a CSV with these required columns:
- `payment_id`
- `amount_paise` (integer paise, not rupees)
- `status` (`SUCCESS`, `FAILED`, `PENDING`, or `REFUNDED`)
- `provider_reference` (optional)

The import is capped at 10,000 rows. Each row is compared with the corresponding PayShield payment.

### 2. Reconciliation outcomes
- `MATCHED`: payment exists and amount and status both match.
- `MISMATCH`: payment exists but amount and/or status differs.
- `MISSING_INTERNAL`: provider statement contains a payment ID that PayShield does not know.

Each import creates a report that can be reopened from Reconciliation & Risk.

### 3. Rules-based risk scoring
Click **Run risk assessment**. This demo score uses:
- High payment amount
- Failed payment attempts
- Number of payments by the same customer email in the last hour

Scores are capped at 100: LOW (0–29), MEDIUM (30–59), HIGH (60–100). The reasons are shown beside each payment.

## API endpoints
- `POST /api/reconciliation/import?filename=statement.csv` – raw CSV request body
- `GET /api/reconciliation/runs` – recent imports
- `GET /api/reconciliation/runs/{run_id}` – report details
- `POST /api/risk/assess` – recalculate scores
- `GET /api/risk/assessments` – current scores

## Important limitations
This is an educational sandbox. Provider statements are uploaded manually; no bank or payment-provider account is connected. The risk score is a transparent demonstration rule set, not a machine-learning model, fraud verdict, or production compliance control. Reconciliation is based on payment ID, amount and status; it does not yet support fuzzy matching, settlement windows, partial settlements, fees, chargebacks or multi-currency statements.

## Safe upgrade
The Phase 3 schema is created with `CREATE TABLE IF NOT EXISTS` at backend startup. It is additive and does not drop or rewrite existing payment, refund, retry or webhook records. Do not run `docker compose down -v`, because `-v` deletes the PostgreSQL data volume.
