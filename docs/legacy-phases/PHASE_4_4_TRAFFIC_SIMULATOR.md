# Phase 4.4 — Payment Traffic Simulator

## Purpose
The traffic simulator generates controlled batches of sandbox payment records and sends them through the same PayShield provider-selection and provider-charge path used by normal payment simulation.

## UI
Open **Traffic Simulator** in the sidebar. Configure:
- Number of payments: 1–100
- Amount per payment (INR)
- Target success probability: 0–100%
- Routing strategy: balanced, reliability, speed or cost
- Payment method

Select **Run traffic simulation**. The page displays completed, successful, failed and error counts, the observed success percentage, each generated payment/provider outcome, and recent run history.

## API
- `POST /api/traffic-simulator/run`
- `GET /api/traffic-simulator/runs?limit=10`

Example request:
```json
{
  "count": 20,
  "amount_paise": 10000,
  "success_rate": 90,
  "routing_strategy": "balanced",
  "method": "UPI"
}
```

The success percentage is a probability target used to generate each outcome independently; the observed percentage in a finite batch can differ from the target. The selected routing strategy chooses a provider for each payment using current provider snapshots. Each generated payment is persisted in the normal payments table and produces normal payment events, audit entries and webhook events. A separate traffic run summary is stored in `traffic_simulation_runs`.

## Safety and limitations
This is a local educational simulator. It creates payment rows in the local sandbox database and sends simulated requests to local provider containers. It does not connect to banks, UPI rails or live payment processors. The maximum batch size is 100 per request. Provider simulator counters are in-memory and reset when a provider container is recreated; the traffic run history is persisted in PostgreSQL.

## Manual verification
1. Open `/docs` and inspect the two traffic simulator endpoints.
2. Run a batch of 10 payments with 90% target success and balanced routing.
3. Confirm 10 payments appear in Transactions.
4. Confirm run results show completed=10 and successful+failed+errors=10.
5. Open Providers and confirm provider request counters have increased.
6. Ask the AI Analytics Assistant for the total payment count; it should include the generated records.
7. Refresh the Traffic Simulator page; the run should remain in Recent simulation runs.
