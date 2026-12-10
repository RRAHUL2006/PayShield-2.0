# PayShield Phase 2.2 – Multiple Payment Failure Scenarios

## What changed
The transaction table now lets you choose a failure scenario before clicking **Simulate failure**. The backend stores the selected code, category, description, and retry eligibility in `failure_reasons`. The mock provider receives the same failure code so the simulated provider result is traceable.

## Available scenarios

| Failure code | Meaning | Retry policy in this sandbox |
|---|---|---|
| `NETWORK_TIMEOUT` | Provider response exceeded the configured timeout | Eligible, subject to provider status verification |
| `INSUFFICIENT_FUNDS` | Customer account has insufficient funds | Not eligible |
| `ISSUER_DECLINED` | Issuer declined the transaction | Not eligible |
| `INVALID_ACCOUNT` | Account information is invalid | Not eligible |
| `RATE_LIMIT` | Provider rate limit was exceeded | Eligible after waiting; this demo schedules the retry immediately |
| `PROVIDER_UNAVAILABLE` | Provider is temporarily unavailable | Eligible |
| `AUTH_FAILED` | Provider authentication/configuration failed | Not eligible until corrected |
| `INVALID_DETAILS` | Payment details are invalid | Not eligible |
| `BANK_DECLINED` | Bank declined the payment | Not eligible |

These are deterministic sandbox scenarios, not real bank responses. The retry flags are educational policy choices and must be adapted to provider-specific rules in production.

## How to test
1. Open **Transactions**.
2. For a PENDING payment, select a failure scenario from the dropdown beside the action buttons.
3. Click **Simulate failure**.
4. Open the payment ID.
5. Confirm the failure code, description, retryable flag, and payment event history.
6. Try Retry on a retryable scenario such as `PROVIDER_UNAVAILABLE`; then try a non-retryable scenario such as `INSUFFICIENT_FUNDS` and confirm it is rejected.

## Important safety note
A timeout is an uncertain outcome, not proof of a failed charge. PayShield's provider-timeout test records the provider result before delaying its response, then queries the provider by the same payment ID. Never issue a new charge merely because the original request timed out.

## Interview questions

**Why are some failures retryable and others not?**
Transient infrastructure failures may recover, while insufficient funds, invalid details, issuer declines, and authentication errors require a change in customer input or system configuration.

**What is rate limiting?**
A provider limits how many requests a client may send in a time window. The caller should respect the provider's retry guidance and backoff policy.

**Does a timeout prove that the payment failed?**
No. The provider may have processed the payment but the response was delayed or lost. Query the provider using the original payment reference before deciding whether another attempt is safe.

**Is this connected to a real bank or UPI network?**
No. This is a local mock provider and sandbox-only simulation.
