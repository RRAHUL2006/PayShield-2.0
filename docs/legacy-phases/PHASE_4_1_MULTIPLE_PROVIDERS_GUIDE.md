# PayShield Phase 4.1 – Multiple Simulated Payment Providers

## Added
- Three independent provider simulator containers: Alpha, Beta and Gamma.
- Provider profile API: `GET /api/providers`.
- Provider selection for each pending payment in Transactions.
- Provider identity and provider reference included in payment event and response data.
- Providers dashboard with target success rate, base latency, cost and in-memory traffic counters.

## Simulated profiles
| Provider | Target success rate | Base latency | Cost |
|---|---:|---:|---:|
| Alpha | 98% | 250 ms | 150 paise |
| Beta | 95% | 120 ms | 110 paise |
| Gamma | 90% | 180 ms | 80 paise |

These are fictional teaching values. SUCCESS/FAILED remains selected by the sandbox user; target success rates do not randomly determine outcomes yet. Phase 4.2/4.3 will implement performance analysis and routing decisions.

## Run
```powershell
docker compose up --build
```
Frontend: http://localhost:5173
Provider API: http://localhost:8000/api/providers

## Test
1. Open Providers and confirm Alpha, Beta and Gamma are available.
2. Open Transactions and choose a provider for a PENDING payment.
3. Click Success or Simulate failure.
4. Open payment details and inspect the provider metadata in the event.
5. Refresh Providers to see that provider's request counters.

All providers are local mock services; no real payment is sent. Do not run `docker compose down -v` because it deletes the PostgreSQL volume.
