# Security and operations

## Roles
ADMIN can do everything. OPERATOR creates payments, requests refunds, manages webhooks and reconciliation. APPROVER decides refund and configuration approvals. VIEWER reads.

## Agents
Agents and the Claude ops assistant run with the permissions of the person who invoked them. They cannot approve, execute or settle anything. Their only write tools create requests that wait for a human.

## Secrets
API keys and webhook secrets are shown once and stored hashed or masked. Logs and traces redact emails, card numbers and tokens.

## Daily checks
Look at open circuits, the dead-letter queue, the outbox backlog, open reconciliation cases and pending approvals. A growing outbox backlog means the relay is not running; a growing dead-letter queue means automatic recovery is failing.
