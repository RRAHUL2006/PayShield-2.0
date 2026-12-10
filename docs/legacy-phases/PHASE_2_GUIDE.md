# PayShield Phase 2 – Payment Reliability

## What this phase adds

1. **Safe payment retries**: a failed payment can be retried only when its latest recorded failure is marked retryable. The demo allows up to three retry attempts per payment. Each retry requires an `Idempotency-Key`, so replaying the same retry request does not create another attempt. A retry moves the simulated payment from `FAILED` back to `PENDING`; the operator then simulates its next result.
2. **Webhook endpoints**: merchants can register public HTTPS endpoints. PayShield creates a signing secret and signs event bodies with HMAC-SHA256 in the `X-PayShield-Signature` header.
3. **Background delivery worker**: an asynchronous worker claims due delivery rows with PostgreSQL `FOR UPDATE SKIP LOCKED`, sends notifications without blocking the payment API request, and records results.
4. **Delivery retry policy**: failed deliveries are retried with exponential delays (2, 4, 8, 16 seconds), up to five total attempts. Non-2xx responses and network errors are logged. Manual retry is available for exhausted/failed deliveries through the API.
5. **Operational UI**: Transactions includes a Retry action for eligible failed payments; Webhooks page shows endpoint registrations and delivery logs.

## Technology choices

- **FastAPI / Python**: REST endpoints, input validation, orchestration, and asynchronous worker lifecycle.
- **PostgreSQL**: durable retry and webhook delivery queues, event records, uniqueness constraints, and concurrent job claiming.
- **httpx**: asynchronous HTTP delivery with a bounded timeout and redirects disabled.
- **HMAC-SHA256**: lets a receiving system verify that a webhook body was signed using the shared secret.
- **C++20**: adds an explicit `retry` command for the `FAILED -> PENDING` retry transition while retaining the original terminal transition rules.
- **React**: exposes retry controls, webhook registration, and delivery history.
- **Docker Compose**: runs the API worker inside the backend service alongside PostgreSQL and Redis.

## Important design and safety notes

- This is still a **sandbox simulation**. Retry schedules a new simulated attempt; it does not contact a bank, UPI network, or payment provider.
- The retry endpoint checks the latest failure reason and refuses non-retryable failures such as bank declines, insufficient funds, and invalid details.
- The retry cap is three per payment. Retry idempotency is scoped by `(payment_id, idempotency_key)`.
- Webhook registration requires HTTPS and rejects hostnames resolving to non-public IP addresses. The worker disables redirects and uses a five-second timeout. This is a learning prototype; a production deployment should add stronger egress controls, DNS pinning/rebinding protection, secret rotation, endpoint ownership controls, rate limiting, dead-letter operations, and multi-worker observability.
- Signing secrets are returned only at endpoint creation. Store them securely; this demo does not provide a secret-reveal endpoint.
- A single backend process runs the worker. For production, use a dedicated worker deployment and a managed queue or robust database-backed queue design.

## API endpoints added

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/api/payments/{payment_id}/retry` | Schedule an eligible retry; requires `Idempotency-Key` |
| GET | `/api/payments/{payment_id}/retries` | Read retry history |
| POST | `/api/webhooks` | Register a signed webhook endpoint |
| GET | `/api/webhooks` | List registered endpoints (secrets omitted) |
| PATCH | `/api/webhooks/{endpoint_id}?enabled=true/false` | Enable or disable endpoint |
| GET | `/api/webhooks/deliveries` | Inspect delivery attempts |
| POST | `/api/webhooks/deliveries/{delivery_id}/retry` | Manually retry a failed delivery |

Existing payment creation, listing, details, simulation, refund, analytics, and CSV endpoints remain available.

## How to run

From `MINI-PAYMENT-GATEWAY` in PowerShell:

```powershell
docker compose up --build
```

Open `http://localhost:5173` and select **Webhooks**. The API documentation is at `http://localhost:8000/docs`.

## How to test safe retries

1. Create a sandbox payment.
2. In Transactions, mark it Failed. The UI uses `NETWORK_TIMEOUT`, which is retryable.
3. Click Retry. The payment returns to PENDING and retry history is stored.
4. Mark it Success or Failed to simulate the next attempt's outcome.
5. Open API docs and call `GET /api/payments/{payment_id}/retries` to inspect attempts.
6. Repeat until the three-attempt limit is reached.

A failure created with `BANK_DECLINED`, `INSUFFICIENT_FUNDS`, or `INVALID_DETAILS` is not retryable. The API rejects retrying it.

## How to test webhooks

1. Register an HTTPS endpoint you control on the Webhooks page or through `POST /api/webhooks`.
2. Copy the returned signing secret immediately.
3. Create a payment or simulate a payment status change.
4. Inspect **Delivery attempts** or `GET /api/webhooks/deliveries`.
5. The worker records HTTP response, attempts, status, and last error. A non-2xx response is retried with backoff.

Do not use a private/local URL; the API intentionally rejects private and loopback destinations.

## Interview questions and answers

**Q1. What is a payment retry?**  
A payment retry is another attempt to complete a payment that previously failed. It should only happen when the failure is considered temporary and retry-safe.

**Q2. Why should we not retry every failed payment?**  
Some failures need customer action or are definitive, such as insufficient funds, invalid details, or a bank decline. Retrying them automatically wastes resources and can create a poor customer experience.

**Q3. How does PayShield prevent duplicate retry requests?**  
The retry API requires an idempotency key and stores it with the payment ID under a unique constraint. Repeating the same key returns the existing attempt.

**Q4. What is a webhook?**  
A webhook is an HTTP notification sent to another application when an event occurs, such as payment success or refund completion.

**Q5. Why use a background worker for webhooks?**  
The payment API should not wait for a merchant's server to respond. A background worker delivers events separately, records failures, and retries later.

**Q6. What is HMAC-SHA256 used for?**  
It creates a keyed signature over the exact webhook body. The receiver recomputes the signature using the shared secret to verify authenticity and integrity.

**Q7. Why use exponential backoff?**  
It increases the wait between repeated failures, reducing pressure on an unavailable receiver. This implementation uses bounded delays and a maximum attempt count.

**Q8. What does `FOR UPDATE SKIP LOCKED` do?**  
It locks a selected database row while a worker claims it and skips rows already locked by another worker. This helps multiple workers avoid processing the same queue item simultaneously.

**Q9. What is at-least-once delivery?**  
A delivery system may send the same event more than once, for example if the receiver processed it but the response was lost. Receivers should deduplicate events using a stable event ID and be idempotent.

**Q10. Why must webhook receivers verify signatures?**  
Signature verification helps ensure the request came from a party holding the shared secret and that the body was not modified in transit.

**Q11. Why are redirects disabled for webhook delivery?**  
Following redirects can send a signed payload to a different destination. Disabling redirects reduces that risk and keeps delivery behavior explicit.

**Q12. Why use PostgreSQL for a small background queue?**  
It already stores the system's durable data and supports transactions, row locks, and `SKIP LOCKED`. A separate message broker can be introduced when scale or isolation requirements justify it.

## New key terminology

- **Retry policy**: rules for deciding whether, when, and how often to retry.
- **Retryable failure**: a failure that may succeed on another attempt without customer changes.
- **Webhook endpoint**: the receiver URL registered by a merchant.
- **Webhook delivery**: one attempt to send an event to an endpoint.
- **HMAC**: keyed message authentication code used to verify message integrity/authenticity.
- **Exponential backoff**: a retry delay that grows exponentially after each failure.
- **At-least-once delivery**: delivery semantics where an event may be delivered more than once.
- **Idempotent consumer**: a receiver that safely handles duplicate event deliveries.
- **Dead-letter / exhausted delivery**: a message that has used its allowed attempts and needs investigation or manual retry.
- **`SKIP LOCKED`**: PostgreSQL row-locking option useful for concurrent workers claiming queue jobs.
- **SSRF**: server-side request forgery, where an attacker tricks a server into requesting internal resources; webhook URL validation helps reduce this risk.

## Phase 2 acceptance checklist

- [ ] Existing create/list/details/simulate/refund APIs still work.
- [ ] Only retryable failed payments can be retried.
- [ ] Duplicate retry idempotency keys do not create duplicate attempts.
- [ ] Retry limit is enforced.
- [ ] Webhook endpoint registration rejects non-HTTPS and non-public destinations.
- [ ] Payment events enqueue webhook delivery rows.
- [ ] Worker records success/failure and retries transient delivery failures.
- [ ] UI displays webhook endpoints and delivery history.


## Phase 2.1 extension: real HTTP timeout simulation

See [PHASE_2_1_PROVIDER_TIMEOUT_GUIDE.md](PHASE_2_1_PROVIDER_TIMEOUT_GUIDE.md). The stack now includes a separate mock provider service and a Slow provider test action. The backend uses a real HTTP timeout and status lookup to resolve uncertain outcomes.
