"""Deterministic failure classification and backoff. No AI is involved in deciding what is safe to retry."""
from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Classification:
    code: str
    category: str                 # one of the eight classes from the spec
    description: str
    retryable: bool
    certainty: str                # NOT_EXECUTED | EXECUTED_FAILED | UNKNOWN
    backoff_multiplier: float = 1.0


# category names
TEMPORARY_NETWORK = "TEMPORARY_NETWORK"
PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
RATE_LIMITED = "RATE_LIMITED"
INVALID_REQUEST = "INVALID_REQUEST"
INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"
PROVIDER_REJECTION = "PROVIDER_REJECTION"
UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"

_TABLE = {
    "NETWORK_ERROR": Classification("NETWORK_ERROR", TEMPORARY_NETWORK, "Connection to the provider failed before the request was processed.", True, "NOT_EXECUTED"),
    # v1 code: provider explicitly reported an upstream network timeout as a failed (not executed) charge
    "NETWORK_TIMEOUT": Classification("NETWORK_TIMEOUT", TEMPORARY_NETWORK, "The provider reported an upstream network timeout and did not execute the payment.", True, "EXECUTED_FAILED"),
    "PROVIDER_TIMEOUT": Classification("PROVIDER_TIMEOUT", PROVIDER_TIMEOUT, "The provider did not answer in time; the payment may have been executed.", False, "UNKNOWN"),
    "PROVIDER_UNAVAILABLE": Classification("PROVIDER_UNAVAILABLE", PROVIDER_UNAVAILABLE, "The provider is temporarily unavailable and did not process the request.", True, "NOT_EXECUTED"),
    "RATE_LIMIT": Classification("RATE_LIMIT", RATE_LIMITED, "The provider rejected the request because its rate limit was exceeded.", True, "NOT_EXECUTED", 2.0),
    "INVALID_REQUEST": Classification("INVALID_REQUEST", INVALID_REQUEST, "The payment request was invalid.", False, "NOT_EXECUTED"),
    "INVALID_DETAILS": Classification("INVALID_DETAILS", INVALID_REQUEST, "The supplied payment details were invalid.", False, "EXECUTED_FAILED"),
    "INVALID_ACCOUNT": Classification("INVALID_ACCOUNT", INVALID_REQUEST, "The account identifier or account details are invalid.", False, "EXECUTED_FAILED"),
    "INSUFFICIENT_FUNDS": Classification("INSUFFICIENT_FUNDS", INSUFFICIENT_FUNDS, "The account does not have enough available funds.", False, "EXECUTED_FAILED"),
    "BANK_DECLINED": Classification("BANK_DECLINED", PROVIDER_REJECTION, "The issuing bank declined the payment.", False, "EXECUTED_FAILED"),
    "ISSUER_DECLINED": Classification("ISSUER_DECLINED", PROVIDER_REJECTION, "The card or payment issuer declined this transaction.", False, "EXECUTED_FAILED"),
    "AUTH_FAILED": Classification("AUTH_FAILED", PROVIDER_REJECTION, "Provider authentication failed; credentials or configuration must be corrected.", False, "NOT_EXECUTED"),
    "PROVIDER_REJECTION": Classification("PROVIDER_REJECTION", PROVIDER_REJECTION, "The provider rejected the payment.", False, "EXECUTED_FAILED"),
    "PROVIDER_STATUS_UNKNOWN": Classification("PROVIDER_STATUS_UNKNOWN", UNKNOWN_OUTCOME, "The provider outcome could not be confirmed; reconcile before any retry.", False, "UNKNOWN"),
    "UNKNOWN_OUTCOME": Classification("UNKNOWN_OUTCOME", UNKNOWN_OUTCOME, "The provider outcome could not be confirmed; reconcile before any retry.", False, "UNKNOWN"),
}
_DEFAULT = Classification("UNKNOWN_OUTCOME", UNKNOWN_OUTCOME, "Unrecognised provider failure; treated as an uncertain outcome.", False, "UNKNOWN")

INFRASTRUCTURE_CATEGORIES = {TEMPORARY_NETWORK, PROVIDER_TIMEOUT, PROVIDER_UNAVAILABLE, RATE_LIMITED, UNKNOWN_OUTCOME}


def classify(code: str | None) -> Classification:
    """Unknown codes are treated as UNKNOWN (the safe default): never retried blindly."""
    return _TABLE.get((code or "").upper(), _DEFAULT)


def is_infrastructure_failure(code: str | None) -> bool:
    """Business declines are not evidence that the provider is unhealthy; infrastructure faults are."""
    return classify(code).category in INFRASTRUCTURE_CATEGORIES


def backoff_delay(attempt: int, base: float, cap: float, multiplier: float = 1.0,
                  rng: random.Random | None = None, jitter: float = 0.25) -> float:
    """Exponential backoff with bounded jitter: min(cap, base * 2^(attempt-1) * multiplier) * (1 + U[0,jitter])."""
    raw = min(cap, base * (2 ** max(attempt - 1, 0)) * multiplier)
    j = (rng or random).random() * jitter
    return round(raw * (1 + j), 3)
