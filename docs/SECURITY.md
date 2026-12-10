# Security model

| Area | Control | Where / proof |
|---|---|---|
| Authentication | bcrypt password hashes (rounds configurable, default 12); short-lived JWT (HS256, `JWT_TTL_MINUTES`); API keys stored only as hashes, shown once | `security.py`; `test_api.py::test_login_and_me`, `test_bad_credentials_look_identical_for_unknown_and_known_users` |
| Authorization (RBAC) | permission table enforced in the API and again in services; per-user approval limits | `security.PERMISSIONS`; `test_four_eyes_and_role_enforced` |
| Rate limiting | Redis counters per identity; stricter limit on login | `test_api.py` rate-limit tests |
| Secrets | only from environment; `.env` git-ignored; startup refuses weak `JWT_SECRET` or demo users in production | `config.validate_for_runtime` |
| Errors | validation errors never echo submitted values; unexpected errors return a generic 500 with a `request_id` | `test_api.py` error-hygiene tests |
| Headers | `X-Content-Type-Options`, `Cache-Control: no-store`, strict CSP, frame denial on the API; nginx adds the same for the UI | `main.py`, `frontend/nginx.conf` |
| Webhooks | HMAC-SHA256 signature (legacy and `t=…,v1=…` timestamped), 5-minute replay window, secret shown once, SSRF block on private/link-local/metadata addresses, payloads carry no PII | `services/webhooks.py` |
| Money integrity | integer paise everywhere; C++ validation; row locks; DB CHECK on refund totals | `refunds.py`, migration `0002` |
| Audit | every sensitive action writes `audit_logs` (actor, role, request id) | `services/audit.py` |
| Config changes | routing-policy changes are approval requests, not direct writes | `services/config_changes.py` |
| CSV export/import | exported cells that start with `=`, `+`, `-`, `@` are neutralised (spreadsheet injection) | `traffic_sim.to_csv`, payments export |

## AI-specific controls

1. **Capability limits** — 14 tools; none approves/executes/settles. Tool calls run with the **invoking human's** permissions; a VIEWER's assistant cannot create requests.
2. **One choke point** — `agents/tools.py::execute_tool`: unknown tool → refused; permission check; pydantic argument validation; result sanitised and size-capped; audit row.
3. **Untrusted data handling** — `agents/safety.py`: clause-level removal of instruction-like text, `<untrusted_data>` wrapping, PII keys dropped, strict ID validation.
4. **Output validation** — model JSON must match the schema; actions outside the allow-list and invented identifiers are discarded; the model never decides refund *eligibility* (rules do).
5. **Human gate** — agent-created refund/config requests are attributed to the invoking human, so four-eyes blocks self-approval; resuming a paused workflow re-reads the decision from the database.
6. **Iteration cap** — `AGENT_MAX_ITERATIONS` bounds tool loops.
7. **Observability without leaks** — LangSmith client built with `hide_inputs/hide_outputs` redaction; tracing is off unless explicitly enabled **and** keyed.

## Known gaps (be honest about them)

* JWTs are not revocable before expiry (deactivating a user is checked on each request, but a stolen token lives until TTL); no refresh-token rotation.
* No MFA, no SSO. The sandbox UI stores the token in `sessionStorage`; a production UI would prefer an `HttpOnly` cookie plus CSRF protection.
* Rate limiting is per identity/IP, not per tenant. No WAF, no TLS termination in Compose (put a TLS proxy in front).
* Prompt-injection defence is layered mitigation, not a proof; the strongest control is that the model has no dangerous capability.
* Not PCI-DSS scoped: there are no card numbers in this system by design.
