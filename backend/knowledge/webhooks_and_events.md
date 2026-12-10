# Webhooks and events

## Event pipeline
State changes write an event to the transactional outbox in the same database transaction. A relay publishes events to consumers. Consumers record each processed event so redelivery is harmless. After repeated failures an event moves to the dead-letter queue.

## Webhook delivery
Each subscribed endpoint receives a signed POST. Headers carry an HMAC-SHA256 signature, a timestamp and the event id. Receivers must verify the signature, reject timestamps older than five minutes, and de-duplicate on the event id.

## Retry and dead letters
A non-2xx answer or network error is retried with exponential backoff up to WEBHOOK_MAX_ATTEMPTS and then marked DEAD. A replay creates a new delivery linked to the original.

## Common failures
HTTP 4xx from the receiver usually means a wrong URL, a signature check failing on the receiver, or the receiver rejecting the payload; fix the receiver. HTTP 5xx or timeouts mean the receiver is down or slow; replay after it recovers. A blocked URL means the endpoint resolves to a private address and was refused for safety.

## Payload privacy
Webhook payloads contain identifiers, statuses and amounts, never customer names or emails.
