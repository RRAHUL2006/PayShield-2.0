# Failure handling and recovery

## Failure classes
Eight classes: temporary network, provider timeout, provider unavailable, rate limited, invalid request, insufficient funds, bank or issuer decline, and unknown outcome. Business declines such as insufficient funds or bank decline are final and are never retried automatically.

## Timeouts are not failures
A provider timeout does not mean the payment failed. Procedure: look the payment up at the provider using the idempotency key. If the provider shows a successful capture, mark SUCCEEDED. If the provider confirms it has no record and supports authoritative lookup, a retry or failover is safe. If the lookup is unavailable, hold the payment in REQUIRES_RECONCILIATION and retry the lookup with backoff.

## Retry policy
Transient failures (network, unavailable, rate limit) retry with exponential backoff and jitter up to MAX_RETRIES. After the last attempt the payment fails and an entry is written to the dead-letter queue for an operator.

## Provider failover
A failover to a different provider happens only when the first provider confirmed it did not execute the payment. The failed provider is excluded for the next attempt unless no other provider supports the currency and method.

## Dead-letter queue
Items arrive when automatic recovery gives up. Replay re-enters the normal idempotent pipeline; it never bypasses safety checks. Discarding requires a written reason.
