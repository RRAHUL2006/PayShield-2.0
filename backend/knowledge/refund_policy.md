# Refund policy

## Who can refund
Refunds need human approval. An operator or an agent can create a refund request. A different person with the APPROVER or ADMIN role must approve it (four-eyes rule). An approver may be limited to an amount; larger refunds need an ADMIN.

## Partial and multiple refunds
A payment can be refunded in several partial refunds. The sum of completed, approved and pending refunds can never exceed the amount paid. Pending requests reserve their amount so two requests cannot together over-refund.

## Expiry and rejection
An approval expires after the configured window and the reserved amount is released. A rejection needs a reason and also releases the amount.

## Uncertain refunds
If the provider times out on a refund, the refund is UNKNOWN and its amount stays reserved. The system looks up the refund by its refund key. It replays the same key only when the provider is idempotent. An uncertain refund opens a reconciliation case.

## Payment status after refunds
After the first partial refund the payment is PARTIALLY_REFUNDED. When refunds reach the full amount it becomes REFUNDED.
