# PayShield Phase 4.2 – Provider Performance Monitoring

## What this phase adds
The Providers page now includes:
- Fleet summary: provider availability, total simulated requests, successful requests and failed requests.
- Per-provider observed success rate, average response latency and configured processing cost.
- A comparison table to compare reliability, speed and cost side by side.
- A clear distinction between configured target success rate and observed success rate.
- Refresh action to retrieve the latest provider simulator snapshots.

## Data meaning and limitations
- Provider counters and latency measurements come from each simulator's in-memory metrics.
- Counters reset when the individual provider simulator container is recreated.
- The target success rate is a configured teaching profile; it does not randomly determine outcomes.
- Observed success rate is calculated from requests actually sent to that simulator.
- Average latency is the simulator's measured request duration, including its configured delay.
- Cost is a simulated per-request processing cost, not a real commercial quote.
- No real bank, UPI network or payment processor is connected.

## Run
From the folder containing `docker-compose.yml`:
```powershell
docker compose up --build
```
Open http://localhost:5173 and select Providers.

## Test
1. Process one pending payment using Alpha, one using Beta and one using Gamma.
2. Open Providers and click Refresh.
3. Confirm each provider's request count and success/failure counters.
4. Compare observed success rate and average latency. With one successful request per provider, observed success rate will be 100% for each provider that processed one request.
5. Simulate a failed payment through one provider and refresh again. Its failure count should increase and its observed success rate should change.

## Interview concepts
- Success rate = successful requests / total requests × 100.
- Average latency = total measured response time / number of measured requests.
- Availability is whether the provider health/profile endpoint responds.
- Target metrics are configured expectations; observed metrics are measured from traffic.
- A production-grade monitoring system would persist metrics, use time windows, handle outliers, and export telemetry to a monitoring platform.
