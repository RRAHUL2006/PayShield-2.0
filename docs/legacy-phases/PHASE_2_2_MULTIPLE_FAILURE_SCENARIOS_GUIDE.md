# PayShield Phase 2.2 – Multiple Payment Failure Scenarios

## What changed
- Transactions now show a failure-scenario selector for PENDING payments.
- The selected failure code is sent to the FastAPI backend and the mock provider.
- The provider simulator records the outcome and failure code before returning.
- The backend stores a categorized failure reason and retry eligibility in PostgreSQL.
- Existing slow-provider timeout behavior is retained.

## Supported scenarios

| Code | Category | Retry eligible in this demo |
|---|---|---|
| NETWORK_TIMEOUT | NETWORK | Yes |
| INSUFFICIENT_FUNDS | INSUFFICIENT_FUNDS | No |
| ISSUER_DECLINED | BANK_DECLINED | No |
| INVALID_ACCOUNT | INVALID_DETAILS | No |
| RATE_LIMIT | PROVIDER_CAPACITY | Yes |
| PROVIDER_UNAVAILABLE | PROVIDER | Yes |
| AUTH_FAILED | PROVIDER_CONFIGURATION | No |
| BANK_DECLINED | BANK_DECLINED | No |
| INVALID_DETAILS | INVALID_DETAILS | No |

These are simplified sandbox policies, not universal payment-network rules. A timeout can have an unknown provider outcome; PayShield performs a provider status inquiry before deciding the final state. A production integration must follow the provider's specific retry guidance and reconcile uncertain outcomes before resubmitting.

## Run
From the `MINI-PAYMENT-GATEWAY` directory:

```powershell
docker compose up --build
```

Open http://localhost:5173, create a new payment, then open Transactions. For a PENDING payment, choose a failure scenario and click **Simulate failure**. Open the payment ID to inspect its failure classification and event history.

For a retry test:
1. Simulate `PROVIDER_UNAVAILABLE`.
2. Confirm the payment is FAILED and its failure details say Retryable: Yes.
3. Click Retry; the payment returns to PENDING with a scheduled retry record.
4. Simulate SUCCESS on the pending retry.

For a non-retryable test:
1. Create another payment.
2. Simulate `INSUFFICIENT_FUNDS`.
3. Confirm Retryable: No.
4. The Retry API should reject scheduling with HTTP 409.

## Data safety
This update is additive to the existing application. It does not drop tables or require deleting the PostgreSQL volume. Do not use `docker compose down -v`.
