# SDE interview guide — what PayShield 2.0 demonstrates

Use this as a map from *interview concept* → *code* → *test that proves it* → *question you will be asked*. Every test named here exists and passes (`backend/tests`).

## The 15 concepts

| # | Concept | In plain words | Code | Proof |
|---|---|---|---|---|
| 1 | **Idempotency** | Doing the same request twice has the effect of once | `services/payments.py::create_payment` (fingerprint + `ON CONFLICT`), provider key `payment:provider:attempt` | `test_duplicate_request_replays_same_payment`, `test_same_key_different_body_conflicts`, `test_idempotency_under_concurrency` |
| 2 | **State machine** | Only listed transitions are legal; one place decides | `cpp-engine/include/payshield/state.hpp`, `engine.py` | `test_engine_contract.py`, C++ unit tests |
| 3 | **Timeouts ≠ failures** | "No answer" means *unknown*; never charge again until proven safe | `orchestrator.resolve_unknown`, `REQUIRES_RECONCILIATION` | `test_timeout_after_success_resolves_by_lookup_without_double_charge`, `test_timeout_with_lookup_down_holds_payment_and_never_retries` |
| 4 | **Three-phase orchestration** | Don't hold DB locks during network calls | `prepare_attempt` / `execute_attempt` / `record_outcome` | `test_worker_crash_mid_attempt_is_recovered_safely` |
| 5 | **Retry with backoff + failure classification** | Retry only what is retryable, with growing delay | `services/failures.py`, `_retry_or_fail` | `test_transient_unavailable_retries_with_backoff_then_succeeds`, `test_business_decline_is_final_and_does_not_trip_circuit` |
| 6 | **Circuit breaker** | Stop hammering a sick dependency; probe to recover | `services/circuit_breaker.py` (state in Postgres, shared by workers) | `test_circuit_opens_blocks_routing_and_recovers_via_half_open`, `test_provider_outage_trips_circuit_and_traffic_fails_over` |
| 7 | **Transactional outbox** | Write the event in the same transaction as the state change | `services/events.py` | `test_inline_pipeline_runs_to_completion_including_relay`, `tests/test_webhooks.py::test_fanout_is_idempotent_per_event` |
| 8 | **At-least-once + idempotent consumers** | You can't get exactly-once delivery; you get safe duplicates | `processed_events`, `FOR UPDATE SKIP LOCKED`, leases | `test_concurrent_workers_claim_disjoint_deliveries`, `test_expired_lease_is_reclaimed_after_worker_crash` |
| 9 | **Dead-letter queue + replay** | Failures that keep failing go to a human, not into a black hole | `services/dlq.py`, webhook `DEAD` | `test_retry_with_backoff_then_dead_letter_without_feedback_loop`, `test_replay_creates_linked_delivery` |
| 10 | **Concurrency control** | Row locks, unique indexes and CHECKs decide races, not hope | `refunds.request_refund` (payment row lock), `approvals.decide` | `test_concurrent_refund_requests_never_exceed_the_payment`, `test_concurrent_approval_has_exactly_one_winner`, `test_concurrent_execution_refunds_once` |
| 11 | **Four-eyes / maker-checker** | The requester cannot approve; approvers have limits; approvals expire and are bound to exact parameters | `services/approvals.py` | `test_four_eyes_and_role_enforced`, `test_approval_is_bound_to_exact_parameters`, `test_expired_approval_cannot_be_used_and_frees_amount` |
| 12 | **Webhook security** | Sign payloads, include a timestamp, block SSRF, no PII | `services/webhooks.py` | `test_signature_roundtrip_tamper_and_replay_window`, `test_ssrf_protection_blocks_internal_targets`, `test_payload_has_no_customer_pii` |
| 13 | **Reconciliation** | Compare two books; auto-fix only the provably safe | `services/reconciliation.py` | `test_amount_mismatch_is_escalated_and_never_auto_fixed`, `test_uncertain_payment_is_auto_resolved_from_provider_evidence` |
| 14 | **Agentic AI with guardrails** | LLM proposes, deterministic code validates, a human authorises | `agents/` | `test_compromised_assistant_cannot_approve_or_use_unknown_tools`, `test_refund_agent_pauses_then_completes_after_human_approval`, `test_llm_invented_action_and_ids_are_dropped` |
| 15 | **Prompt-injection defence** | Data is never instructions; capability is limited even if the model is fooled | `agents/safety.py`, `agents/tools.py` | `test_kb_safety.py`, `test_prompt_injection_in_data_does_not_reach_model_as_instructions` |

## Questions you should be ready for (with the short answer)

**"How do you avoid charging a customer twice?"**
Three layers: (1) the client's `Idempotency-Key` makes creation idempotent; (2) every provider call carries `payment:provider:attempt` so an idempotent provider replays its first answer; (3) after a timeout we *look up* by that key before doing anything, and if we can't tell we hold the payment instead of retrying. Proof: `test_timeout_after_success_resolves_by_lookup_without_double_charge`, and e2e scenario 5 asserts the provider recorded exactly one successful charge.

**"Why not call the provider inside the DB transaction?"**
Because a slow network call would hold row locks and connections. We commit "I am about to try attempt N" first, call, then commit the result. The cost is a crash window between the two, which recovery handles by treating the payment as *uncertain*, not failed.

**"Exactly-once?"**
It doesn't exist across a network. We implement at-least-once delivery (outbox + retries) with idempotent receivers (dedupe table, idempotency keys), which gives effectively-once effects.

**"What happens if two workers pick the same event?"**
`SELECT … FOR UPDATE SKIP LOCKED` plus a lease timestamp: the second worker skips locked rows; if the first dies, the lease expires and another worker reclaims it (`test_expired_lease_is_reclaimed_after_worker_crash`).

**"How do you stop over-refunding under concurrency?"**
Lock the payment row, sum all *reserving* refunds (including pending approvals and UNKNOWN outcomes), reject if the new amount doesn't fit; a DB CHECK is the backstop. 12 concurrent requests → only those that fit succeed (`test_concurrent_refund_requests_never_exceed_the_payment`).

**"Why is the approver unable to approve their own request?"**
Four-eyes control: compromise of one account must not be enough to move money. Enforced in the service layer (not the UI), tested for humans and for agent-created requests (requests created by an agent are attributed to the human who invoked it).

**"Can the AI move money?"**
No. The tool registry has no approve/execute/settle tool (asserted by a test). Even a fully compromised model can only call allow-listed tools with validated arguments under the *invoking user's* permissions, and refund/config requests still wait for a different human (`test_compromised_assistant_cannot_approve_or_use_unknown_tools`).

**"How do you defend against prompt injection?"**
Assume it will succeed and bound the blast radius: untrusted text is sanitised clause-by-clause and wrapped as `<untrusted_data>`; PII keys are dropped; tool arguments are schema-validated; identifiers the model returns must appear in the evidence it was shown; there is no dangerous tool to call. The system prompt is the *weakest* control, not the main one.

**"Why Postgres full-text search instead of a vector DB?"**
Seven runbooks; the official `postgres:16-alpine` image has no pgvector; FTS is deterministic and testable. The retrieval function is isolated in `agents/kb.py` so embeddings can replace it.

**"What would you change at 100× load?"** See *Scaling* in `ARCHITECTURE.md` (partitioning, CDC relay, replicas, persistent engine process).

## Design decisions worth defending

* **C++ for the money rules** — one tiny, dependency-free, exhaustively tested authority; Python cannot "forget" a check. Trade-off: process-spawn cost per call (documented, replaceable).
* **State in PostgreSQL, not Redis** — circuit breaker, locks, idempotency and outbox need durability and transactions; Redis is only the Celery broker and rate-limit counter.
* **Rules first, LLM second** — every agent has a deterministic fallback, so the system stays useful (and testable) without a model.
* **Human gates are data, not prompts** — approvals are rows with a status, expiry and parameter hash; a resumed workflow re-reads the row.

## Bugs found *by* the tests (good stories)

* Happy-path payments randomly failed because a simulator declined at its configured 95% rate → tests pin success to 100% and inject faults explicitly.
* A timeout confirmed as "not processed" by the provider ended `FAILED` because the *timeout* class was non-retryable → the classification is now overridden when a lookup proves non-execution.
* `CREATE INDEX CONCURRENTLY` in the LangGraph checkpoint setup deadlocked against its own HTTP request's transaction → setup moved to application start-up (found by end-to-end scenario 14).
* Demo e-mail addresses on the `.test` domain were rejected by the e-mail validator → found when starting the real stack, fixed.
