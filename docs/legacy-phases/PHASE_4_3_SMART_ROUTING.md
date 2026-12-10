# PayShield Phase 4.3 – Smart Payment Routing

## Features
- Four deterministic routing strategies: balanced, reliability, speed and cost.
- `GET /api/routing/recommendation?strategy=balanced` returns a provider recommendation and ranked comparison.
- Select `Auto – Smart routing` in Transactions to let the backend choose a provider at payment simulation time.
- The selected strategy is passed to the backend and the resolved provider is recorded in the payment response/event.

## Strategy definitions
- Reliability: highest observed success rate; before a provider has traffic, use its configured target success rate.
- Speed: lowest observed average latency; before traffic, use the configured base latency.
- Cost: lowest simulated processing cost.
- Balanced: normalized score with 50% reliability, 30% latency and 20% cost.

## Test
1. Open Smart Routing and try each strategy.
2. Open Transactions, select a pending payment, choose Auto – Smart routing and click Success.
3. Inspect the notice/payment event to see which provider was selected.
4. Refresh Providers to see updated simulator metrics.

## Limitations
- This is a deterministic educational routing model, not a production-grade payment orchestrator.
- Provider metrics are in-memory and reset when a provider simulator container is recreated.
- Target success rates are configured sample values; observed rates come from actual simulator requests.
- No real payment processor or UPI/bank connection is used.
