# PayShield Phase 2.1 – Real HTTP Timeout Simulation

## What changed

PayShield now runs a separate local mock payment-provider service. The backend sends a real HTTP request to it using `httpx` with a configurable two-second timeout. The provider can delay its response, allowing a genuine client-side HTTP timeout to occur.

The mock provider records the result before delaying its response. If the backend times out, it immediately performs a status lookup using the same payment ID. This demonstrates an important payment-system rule: a timeout does not prove that the payment failed. The provider may have processed it while the response was delayed.

## New user-interface test

On a PENDING transaction, click **Slow provider test**. The frontend requests a successful provider outcome but asks the mock provider to delay its response by 3.5 seconds. The backend's HTTP timeout is 2 seconds, so the charge request times out. The backend then checks provider status and should resolve the payment to SUCCESS.

Expected response details:
- `provider_http_timeout: true`
- `resolved_by_status_check: true`
- `status: SUCCESS`
- Event history includes `PROVIDER_TIMEOUT_STATUS_RESOLVED`

The notice should say that the provider request timed out and status lookup confirmed SUCCESS.

## Why this is safer

A network timeout is an ambiguous outcome. Automatically issuing a new charge can create a duplicate if the provider already processed the first request. PayShield uses the same payment ID as the provider-side idempotency key and checks provider status before deciding the final state.

If status lookup cannot confirm the outcome, the sandbox records `PROVIDER_STATUS_UNKNOWN` as non-retryable. This intentionally blocks automatic retry until the uncertain outcome is investigated.

## Technology stack

- FastAPI mock provider: exposes charge and status endpoints.
- `httpx`: makes an actual HTTP request with a bounded timeout.
- PostgreSQL: stores payment state and an event describing timeout/status resolution.
- React: provides the Slow provider test action and displays the result.
- Docker Compose: runs the mock provider as a separate service.

## Interview questions

**Q1. Does a timeout mean the payment failed?**

No. It means the caller did not receive a response within the configured time. The provider may have processed the payment. The outcome is uncertain until a status inquiry or reconciliation confirms it.

**Q2. How does PayShield simulate a real timeout?**

The backend sends an HTTP request to a separate mock provider using `httpx` with a two-second timeout. The mock provider records the outcome and delays its response for 3.5 seconds. The client therefore experiences an actual HTTP read timeout.

**Q3. Why perform a status lookup after timeout?**

To determine whether the provider processed the payment despite the missing response. This reduces the risk of duplicate charges.

**Q4. How does the mock provider prevent duplicate processing?**

It stores one result per payment ID and returns the same result for repeated requests using that ID. This is a simplified provider-side idempotency model.

**Q5. What if the status lookup also fails?**

The payment outcome remains unknown and is marked non-retryable in this prototype. A production system would continue status inquiry/reconciliation and use provider-specific idempotency guarantees before any new charge attempt.

## Important limitations

This is a local simulation, not a real bank, UPI, card network, or acquiring gateway. The mock provider stores state in memory, so its records reset when its container restarts. Do not treat this implementation as production payment processing.
