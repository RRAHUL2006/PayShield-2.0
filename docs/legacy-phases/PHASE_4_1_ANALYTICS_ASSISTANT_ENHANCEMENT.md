# PayShield Phase 4.1 — Analytics Assistant Enhancement

## What changed

This phase upgrades the existing `GET /api/assistant/ask?question=...` endpoint while preserving the rest of the PayShield backend.

The assistant now recognizes additional natural-language analytics intents:

- Payment summaries and status counts
- Today, yesterday, last 7 days, and this-month payment summaries
- Successful payment volume / revenue
- Payment-method breakdown
- Failure reason breakdown, including retryable counts
- Provider recommendation by reliability, speed, cost, or balanced strategy
- Refund statistics
- Retry-attempt status breakdown
- Webhook delivery health
- Reconciliation overview
- Risk assessment overview
- Seven-day payment trend
- Graceful fallback for unsupported questions

The response keeps the existing JSON shape: `question`, `answer`, `data`, and `source`.

## Important implementation note

This is a deterministic, database-backed analytics assistant using keyword/phrase intent recognition and parameter-free SQL templates. It is not an LLM and does not send payment data to an external AI service. All date filter fragments are selected from fixed, hard-coded SQL expressions; the user's question is never inserted into SQL.

Provider results come from PayShield's simulated provider services. Provider targets must not be described as observed success rates when no provider traffic has been recorded.

## Example questions

```text
Give me an overall payment summary
How many payments were created yesterday?
Show this month's payment summary
What is the successful payment volume today?
Break down payments by method
Which payment method has the most transactions?
Why are payments failing?
Show refund statistics
How many retry attempts have happened?
Are webhook deliveries failing?
Give me the reconciliation overview
Show the risk assessment breakdown
Show the payment trend for the last 7 days
Which provider has the highest success rate?
Which provider has the lowest latency?
```

## Files changed

- `backend/app/main.py` — upgraded assistant endpoint only; other API routes and existing application code are retained.

No database migration, frontend replacement, environment-file replacement, or dependency change is required.

## Rebuild and restart

From the PayShield project root in PowerShell:

```powershell
docker compose build backend
docker compose up -d backend
docker compose ps
Invoke-RestMethod http://localhost:8000/health
```

Do not run `docker compose down -v`; it deletes the PostgreSQL data volume.

## Suggested verification

```powershell
$question = [uri]::EscapeDataString("Break down payments by method")
Invoke-RestMethod "http://localhost:8000/api/assistant/ask?question=$question" | ConvertTo-Json -Depth 10

$question = [uri]::EscapeDataString("Show refund statistics")
Invoke-RestMethod "http://localhost:8000/api/assistant/ask?question=$question" | ConvertTo-Json -Depth 10

$question = [uri]::EscapeDataString("Show the payment trend for the last 7 days")
Invoke-RestMethod "http://localhost:8000/api/assistant/ask?question=$question" | ConvertTo-Json -Depth 10
```

Results depend on which records exist in the local database. Empty tables should return empty/zero analytics rather than fabricated data.
