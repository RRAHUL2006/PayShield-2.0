# Payment lifecycle

## States
A payment moves through CREATED, VALIDATED, PROCESSING, PENDING, SUCCEEDED, FAILED, REQUIRES_RECONCILIATION, REFUND_PENDING, PARTIALLY_REFUNDED and REFUNDED. Every transition is checked by the C++ engine; an illegal transition is rejected. SUCCEEDED always carries a provider reference.

## PENDING versus PROCESSING
PROCESSING means an attempt is in flight at a provider. PENDING means a retry is scheduled after a transient failure. A payment stays in PROCESSING for seconds; if it stays longer than STALE_PAYMENT_SECONDS the monitor moves it to REQUIRES_RECONCILIATION, never to FAILED.

## REQUIRES_RECONCILIATION
The provider outcome is unknown, usually after a timeout or a worker crash. The money may have moved. The system asks the provider for its record by idempotency key. It never charges again until the provider has confirmed the earlier attempt did not execute.

## Terminal states
FAILED and REFUNDED are terminal for money movement. A FAILED payment with a retryable failure can be retried by an operator, up to the configured limit.
