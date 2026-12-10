# Reconciliation runbook

## What reconciliation compares
Status, amount, currency, provider reference and settlement (amount minus fee) between PayShield and the provider statement. Provider records unknown to PayShield, internal captures missing at the provider, and duplicate captures are also detected.

## Case types
STATUS_MISMATCH, AMOUNT_MISMATCH, CURRENCY_MISMATCH, REFERENCE_MISMATCH, SETTLEMENT_MISMATCH, MISSING_INTERNAL, MISSING_PROVIDER, DUPLICATE_RECORD, UNCERTAIN_OUTCOME and UNCERTAIN_REFUND.

## Safe automatic resolution
Only a STATUS_MISMATCH where PayShield is unsettled (pending, processing or requires reconciliation) and the provider reports a terminal state, confirmed by a fresh provider lookup with matching amount and currency, and permitted by policy. Everything else is escalated to a person.

## Never automatic
Amount differences, duplicate captures and missing records are money questions. A person resolves them and records why. CSV statement imports never auto-resolve because a file is not independent provider evidence.

## Duplicate captures
Two successful captures for one payment may be a double charge. Escalate. A human decides on a refund through the normal approval flow.
