# API reference (v2.0)

Base URL `http://localhost:8000/api/v1`. Interactive docs: `/docs` (Swagger) and `/openapi.json`. Everything is also mirrored at the **legacy prefix `/api`** (v1 compatibility) and `GET /health`, `GET /metrics` (Prometheus text) live at the root.

**Auth:** `Authorization: Bearer <jwt>` (from `POST /auth/login`) or `X-API-Key: <key>`. **Idempotency:** `POST /payments` requires an `Idempotency-Key` header; refunds accept one. A `*` marks a required body field. Errors are `{detail, request_id}`; validation errors never echo submitted values.

**Roles:** VIEWER read · OPERATOR create/retry/request/run · APPROVER approve · ADMIN all (see README).

This table is generated from the running application's OpenAPI document (69 operations).


## health

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/health` |  |  |  | Health |

## ready

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/ready` |  |  |  | Ready |

## auth

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/auth/login` | `email`*, `password`* |  |  | Login |
| GET | `/auth/me` |  |  | `authorization`, `x-api-key` | Me |
| POST | `/auth/api-keys` | `name`*, `role` |  | `authorization`, `x-api-key` | Create Api Key |
| GET | `/auth/api-keys` |  |  | `authorization`, `x-api-key` | List Api Keys |
| DELETE | `/auth/api-keys/{key_id}` |  |  | `authorization`, `x-api-key` | Revoke Api Key |

## users

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/users` |  |  | `authorization`, `x-api-key` | List Users |
| POST | `/users` | `email`*, `full_name`, `password`*, `role`*, `approval_limit_paise` |  | `authorization`, `x-api-key` | Create User |
| POST | `/users/{user_id}/deactivate` |  |  | `authorization`, `x-api-key` | Deactivate User |

## payments

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/payments` |  | `status`, `method`, `search`, `provider_id`, `limit`, `offset` | `authorization`, `x-api-key` | List Payments |
| POST | `/payments` | `customer_name`*, `customer_email`*, `amount_paise`*, `currency`, `method`*, `routing_strategy`, `sandbox_scenario` |  | `Idempotency-Key`, `authorization`, `x-api-key` | Create Payment |
| GET | `/payments/export.csv` |  |  | `authorization`, `x-api-key` | Export Csv |
| GET | `/payments/{payment_id}` |  |  | `authorization`, `x-api-key` | Get Payment |
| POST | `/payments/{payment_id}/simulate` |  | `outcome` | `authorization`, `x-api-key` | Sandbox only: dictate the provider's answer for this payment and run it now (v1 /simulate contract). |
| POST | `/payments/{payment_id}/retry` | `reason` |  | `Idempotency-Key`, `authorization`, `x-api-key` | Retry |
| GET | `/payments/{payment_id}/retries` |  |  | `authorization`, `x-api-key` | Retries |
| POST | `/payments/{payment_id}/refunds` | `amount_paise`, `reason` |  | `Idempotency-Key`, `authorization`, `x-api-key` | Creates a refund REQUEST and an approval. No money moves until a human with refund authority approves it. |

## refunds

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/refunds` |  | `status`, `payment_id`, `limit` | `authorization`, `x-api-key` | List Refunds |
| GET | `/refunds/{refund_id}` |  |  | `authorization`, `x-api-key` | Get Refund |

## approvals

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/approvals` |  | `status`, `kind`, `limit` | `authorization`, `x-api-key` | List Approvals |
| GET | `/approvals/{request_id}` |  |  | `authorization`, `x-api-key` | Get Approval |
| POST | `/approvals/{request_id}/approve` |  |  | `authorization`, `x-api-key` | Approve |
| POST | `/approvals/{request_id}/reject` | `notes`, `reason` |  | `authorization`, `x-api-key` | Reject |

## config

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/config/routing-policy/proposals` | `strategy`*, `weights`, `reason` |  | `authorization`, `x-api-key` | Propose Routing |

## providers

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/providers` |  |  | `authorization`, `x-api-key` | List Providers |
| GET | `/providers/{provider_id}/health` |  |  | `authorization`, `x-api-key` | Provider Health |
| PATCH | `/providers/{provider_id}` | `enabled`* |  | `authorization`, `x-api-key` | Patch Provider |
| POST | `/providers/{provider_id}/circuit/reset` |  |  | `authorization`, `x-api-key` | Reset Circuit |

## routing

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/routing/recommendation` |  | `strategy`, `amount_paise`, `currency`, `method` | `authorization`, `x-api-key` | Recommendation |
| GET | `/routing/policy` |  |  | `authorization`, `x-api-key` | Get Policy |

## settings

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/settings` |  |  | `authorization`, `x-api-key` | Get Settings View |

## webhooks

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/webhooks` | `url`*, `description`, `event_types` |  | `authorization`, `x-api-key` | Create Webhook |
| GET | `/webhooks` |  |  | `authorization`, `x-api-key` | List Webhooks |
| PATCH | `/webhooks/{endpoint_id}` |  | `enabled` | `authorization`, `x-api-key` | Toggle Webhook |
| GET | `/webhooks/deliveries` |  | `status`, `limit` | `authorization`, `x-api-key` | List Deliveries |
| POST | `/webhooks/deliveries/{delivery_id}/retry` |  |  | `authorization`, `x-api-key` | v1-compatible: re-queue a failed delivery. For an already-delivered one use /replay (creates a new linked deli |
| POST | `/webhooks/deliveries/{delivery_id}/replay` |  |  | `authorization`, `x-api-key` | Replay Delivery |

## events

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/events/outbox` |  | `status`, `event_type`, `limit` | `authorization`, `x-api-key` | Outbox |

## dead-letters

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/dead-letters` |  | `status`, `source`, `limit` | `authorization`, `x-api-key` | List Dlq |
| POST | `/dead-letters/{dlq_id}/replay` |  |  | `authorization`, `x-api-key` | Replay Dlq |
| POST | `/dead-letters/{dlq_id}/discard` | `reason`* |  | `authorization`, `x-api-key` | Discard Dlq |

## analytics

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/analytics/summary` |  |  | `authorization`, `x-api-key` | Analytics Summary |
| GET | `/analytics/providers` |  |  | `authorization`, `x-api-key` | Analytics Providers |

## audit-logs

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/audit-logs` |  | `limit`, `action`, `entity_type` | `authorization`, `x-api-key` | Audit Logs |

## reconciliation

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/reconciliation/run` | `provider_id`* |  | `authorization`, `x-api-key` | Run Recon |
| POST | `/reconciliation/import` | `filename`, `csv`* |  | `authorization`, `x-api-key` | Import Recon |
| GET | `/reconciliation/runs` |  | `limit` | `authorization`, `x-api-key` | Recon Runs |
| GET | `/reconciliation/runs/{run_id}` |  |  | `authorization`, `x-api-key` | Recon Run |
| GET | `/reconciliation/cases` |  | `status`, `case_type`, `limit` | `authorization`, `x-api-key` | Recon Cases |
| GET | `/reconciliation/cases/{case_id}` |  |  | `authorization`, `x-api-key` | Recon Case |
| POST | `/reconciliation/cases/{case_id}/resolve` | `resolution`*, `dismiss` |  | `authorization`, `x-api-key` | Resolve Case |

## risk

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/risk/assess` |  |  | `authorization`, `x-api-key` | Assess |
| GET | `/risk/assessments` |  |  | `authorization`, `x-api-key` | Assessments |

## agents

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/agents` |  |  | `authorization`, `x-api-key` | List Agents |
| POST | `/agents/{name}/run` | `params` |  | `authorization`, `x-api-key` | Run |
| POST | `/agents/refund/{thread_id}/resume` |  |  | `authorization`, `x-api-key` | Wake a paused refund workflow after a human has decided. The request body carries no decision on purpose. |
| GET | `/agents/executions` |  | `limit` | `authorization`, `x-api-key` | Executions |
| GET | `/agents/workflows` |  |  | `authorization`, `x-api-key` | Workflows |

## assistant

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/assistant/ask` | `question`* |  | `authorization`, `x-api-key` | Ask |
| GET | `/assistant/ask` |  | `q` | `authorization`, `x-api-key` | v1 compatibility (GET ?q=...). |

## knowledge

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| POST | `/knowledge/reindex` |  |  | `authorization`, `x-api-key` | Reindex |
| GET | `/knowledge/search` |  | `q`, `limit` | `authorization`, `x-api-key` | Kb Search |

## simulator

| Method | Path | Body fields | Query | Headers | Notes |
|---|---|---|---|---|---|
| GET | `/simulator/scenarios` |  |  | `authorization`, `x-api-key` | Scenarios |
| POST | `/simulator/run` | `count`, `concurrency`, `amount_paise`, `routing_strategy`, `scenario_mix`, `methods`, `seed` |  | `authorization`, `x-api-key` | Run |
| GET | `/simulator/runs` |  | `limit` | `authorization`, `x-api-key` | Runs |
| GET | `/simulator/runs/{run_id}` |  |  | `authorization`, `x-api-key` | Run Detail |
| GET | `/simulator/runs/{run_id}/report.json` |  |  | `authorization`, `x-api-key` | Report Json |
| GET | `/simulator/runs/{run_id}/report.csv` |  |  | `authorization`, `x-api-key` | Report Csv |
