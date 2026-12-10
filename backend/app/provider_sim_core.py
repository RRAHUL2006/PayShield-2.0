"""Deterministic, thread-safe core of the simulated payment provider.

Used by (a) the HTTP provider simulator service and (b) in-process adapters in tests/dev, so both behave identically.
It models the properties that matter for payment safety:

* idempotency by *provider-facing idempotency key* (a replay never executes twice);
* "response lost" (processed, then the caller times out) vs "never received";
* explicit business declines vs infrastructure errors (503/429/connection failure);
* a statement/listing API for reconciliation and a refund API;
* a ledger of every *executed* charge so tests can prove no double charge ever happened.
"""
from __future__ import annotations

import random
import threading
import time
import uuid
from dataclasses import dataclass, field


class SimError(Exception):
    """Provider answered with an HTTP-level error (request not processed)."""

    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(f"{status} {code} {detail}")
        self.status, self.code, self.detail = status, code, detail


class SimTimeout(Exception):
    """The caller would observe a read timeout (the provider may or may not have processed the request)."""


class SimConnectionError(Exception):
    """Connection could not be established (request definitely not processed)."""


DECLINE_CODES = ("BANK_DECLINED", "ISSUER_DECLINED", "INSUFFICIENT_FUNDS", "INVALID_DETAILS")


@dataclass
class SimProvider:
    provider_id: str = "alpha"
    name: str = "Provider Alpha"
    success_rate: float = 98.0           # percent; used only when the caller does not force an outcome
    base_latency_ms: int = 250
    cost_paise: int = 150
    fee_bps: int = 200                   # settlement fee = 2.00 % of amount
    seed: int | None = None
    # runtime toggles (sandbox admin)
    unavailable: bool = False
    rate_limited: bool = False
    lookup_down: bool = False
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _by_key: dict = field(default_factory=dict, repr=False)
    _by_payment: dict = field(default_factory=dict, repr=False)
    _refunds: dict = field(default_factory=dict, repr=False)
    _scenario_hits: dict = field(default_factory=dict, repr=False)
    _ledger: list = field(default_factory=list, repr=False)   # every real execution
    metrics: dict = field(default_factory=lambda: {"requests": 0, "successes": 0, "failures": 0, "latency_total_ms": 0.0})

    def __post_init__(self):
        self._rng = random.Random(self.seed)

    # ───────────────────────── charges ─────────────────────────
    def charge(self, req: dict) -> dict:
        """req: payment_id, idempotency_key, amount_paise, currency, method, scenario?, outcome?, failure_code?"""
        payment_id = req["payment_id"]
        key = req.get("idempotency_key") or payment_id
        scenario = (req.get("scenario") or "").upper() or None
        with self._lock:
            if self.unavailable:
                raise SimError(503, "PROVIDER_UNAVAILABLE", "provider is down")
            if self.rate_limited:
                raise SimError(429, "RATE_LIMIT", "too many requests")
            hit = self._scenario_hits.get((payment_id, scenario), 0) if scenario else 0
            if scenario:
                self._scenario_hits[(payment_id, scenario)] = hit + 1

            # one-shot transient infrastructure scenarios (first call per payment only)
            if scenario == "TRANSIENT_UNAVAILABLE" and hit == 0:
                raise SimError(503, "PROVIDER_UNAVAILABLE", "scenario")
            if scenario == "TRANSIENT_RATE_LIMIT" and hit == 0:
                raise SimError(429, "RATE_LIMIT", "scenario")
            if scenario == "TRANSIENT_NETWORK" and hit == 0:
                raise SimConnectionError("scenario")
            if scenario == "TIMEOUT_NOT_PROCESSED" and hit == 0:
                raise SimTimeout()                       # request lost: nothing recorded

            existing = self._by_key.get(key)
            if existing is not None:
                # Idempotent replay: return the original result, never execute again.
                if scenario == "TIMEOUT_AFTER_SUCCESS" and hit == 0:
                    raise SimTimeout()
                return {**existing, "duplicate_request": True}

            self.metrics["requests"] += 1
            outcome, code = self._decide(req, scenario)
            latency = self._latency(req)
            record = {
                "payment_id": payment_id, "idempotency_key": key, "provider_id": self.provider_id,
                "provider_name": self.name,
                "provider_reference": f"{self.provider_id.upper()}-{uuid.uuid4().hex[:12].upper()}",
                "status": outcome, "failure_code": code if outcome == "FAILED" else None,
                "amount_paise": int(req["amount_paise"]), "currency": req.get("currency", "INR"),
                "method": req.get("method", "UPI"), "cost_paise": self.cost_paise,
                "fee_paise": int(req["amount_paise"]) * self.fee_bps // 10_000 if outcome == "SUCCESS" else 0,
                "observed_latency_ms": latency, "created_at": time.time(),
            }
            record["settled_paise"] = record["amount_paise"] - record["fee_paise"] if outcome == "SUCCESS" else 0
            self._by_key[key] = record
            self._by_payment.setdefault(payment_id, []).append(record)
            self.metrics["successes" if outcome == "SUCCESS" else "failures"] += 1
            self.metrics["latency_total_ms"] += latency
            if outcome == "SUCCESS":
                self._ledger.append(record["provider_reference"])
            if scenario == "TIMEOUT_AFTER_SUCCESS" and hit == 0:
                raise SimTimeout()                        # processed, but the response never arrives
            return {**record, "duplicate_request": False}

    def _decide(self, req: dict, scenario: str | None) -> tuple[str, str | None]:
        if scenario == "DECLINE_INSUFFICIENT_FUNDS":
            return "FAILED", "INSUFFICIENT_FUNDS"
        if scenario == "DECLINE_BANK":
            return "FAILED", "BANK_DECLINED"
        if scenario == "DECLINE_INVALID":
            return "FAILED", "INVALID_DETAILS"
        if req.get("outcome") in ("SUCCESS", "FAILED"):   # v1 sandbox contract: caller dictates the outcome
            return req["outcome"], req.get("failure_code") or "BANK_DECLINED"
        if self._rng.random() * 100 < self.success_rate:
            return "SUCCESS", None
        return "FAILED", self._rng.choice(DECLINE_CODES)

    def _latency(self, req: dict) -> float:
        return round(self.base_latency_ms * (0.8 + self._rng.random() * 0.4), 1)

    def lookup(self, payment_id: str) -> dict | None:
        with self._lock:
            if self.lookup_down or self.unavailable:
                raise SimError(503, "PROVIDER_UNAVAILABLE", "lookup unavailable")
            records = self._by_payment.get(payment_id)
            if not records:
                return None
            # prefer a successful execution if any (there must never be more than one)
            for rec in reversed(records):
                if rec["status"] == "SUCCESS":
                    return dict(rec)
            return dict(records[-1])

    def successful_executions(self, payment_id: str) -> int:
        with self._lock:
            return sum(1 for r in self._by_payment.get(payment_id, []) if r["status"] == "SUCCESS")

    # ───────────────────────── refunds ─────────────────────────
    def refund(self, req: dict) -> dict:
        """req: refund_key, payment_id, amount_paise, scenario?"""
        key = req["refund_key"]
        scenario = (req.get("scenario") or "").upper() or None
        with self._lock:
            if self.unavailable:
                raise SimError(503, "PROVIDER_UNAVAILABLE", "provider is down")
            hit = self._scenario_hits.get((key, scenario), 0) if scenario else 0
            if scenario:
                self._scenario_hits[(key, scenario)] = hit + 1
            if scenario == "REFUND_TIMEOUT_NOT_PROCESSED" and hit == 0:
                raise SimTimeout()
            if key in self._refunds:
                if scenario == "REFUND_TIMEOUT_AFTER_SUCCESS" and hit == 0:
                    raise SimTimeout()
                return {**self._refunds[key], "duplicate_request": True}
            charge = self.lookup_unchecked(req["payment_id"])
            if charge is None or charge["status"] != "SUCCESS":
                raise SimError(422, "CHARGE_NOT_REFUNDABLE", "no successful charge for payment")
            already = sum(r["amount_paise"] for r in self._refunds.values()
                          if r["payment_id"] == req["payment_id"] and r["status"] == "SUCCESS")
            amount = int(req["amount_paise"])
            if scenario == "REFUND_DECLINED":
                rec = {"refund_key": key, "payment_id": req["payment_id"], "amount_paise": amount, "status": "FAILED",
                       "failure_code": "REFUND_DECLINED", "provider_refund_reference": None}
            elif already + amount > charge["amount_paise"]:
                raise SimError(422, "REFUND_EXCEEDS_CHARGE", "provider refuses over-refund")
            else:
                rec = {"refund_key": key, "payment_id": req["payment_id"], "amount_paise": amount, "status": "SUCCESS",
                       "failure_code": None, "provider_refund_reference": f"{self.provider_id.upper()}-RF-{uuid.uuid4().hex[:10].upper()}"}
            self._refunds[key] = rec
            if scenario == "REFUND_TIMEOUT_AFTER_SUCCESS" and hit == 0:
                raise SimTimeout()
            return {**rec, "duplicate_request": False}

    def lookup_unchecked(self, payment_id: str) -> dict | None:
        records = self._by_payment.get(payment_id)
        if not records:
            return None
        for rec in reversed(records):
            if rec["status"] == "SUCCESS":
                return rec
        return records[-1]

    def lookup_refund(self, refund_key: str) -> dict | None:
        with self._lock:
            if self.lookup_down or self.unavailable:
                raise SimError(503, "PROVIDER_UNAVAILABLE", "lookup unavailable")
            rec = self._refunds.get(refund_key)
            return dict(rec) if rec else None

    # ───────────────────────── statements / sandbox admin ─────────────────────────
    def list_transactions(self) -> list[dict]:
        with self._lock:
            if self.unavailable:
                raise SimError(503, "PROVIDER_UNAVAILABLE", "statement unavailable")
            return [dict(r) for recs in self._by_payment.values() for r in recs]

    def tamper(self, payment_id: str, **changes) -> dict | None:
        """Sandbox-only: alter the provider's record to create reconciliation scenarios."""
        with self._lock:
            records = self._by_payment.get(payment_id)
            if not records:
                return None
            records[-1].update(changes)
            return dict(records[-1])

    def inject(self, record: dict) -> dict:
        """Sandbox-only: add a provider record unknown to PayShield (or a duplicate row)."""
        with self._lock:
            rec = {"idempotency_key": record.get("idempotency_key") or f"ghost-{uuid.uuid4().hex[:8]}",
                   "provider_id": self.provider_id, "provider_name": self.name, "cost_paise": self.cost_paise,
                   "fee_paise": 0, "settled_paise": record.get("amount_paise", 0), "observed_latency_ms": 0,
                   "created_at": time.time(), "currency": "INR", "method": "UPI", "failure_code": None,
                   "provider_reference": f"{self.provider_id.upper()}-{uuid.uuid4().hex[:12].upper()}", **record}
            self._by_payment.setdefault(rec["payment_id"], []).append(rec)
            return dict(rec)

    def configure(self, **toggles) -> dict:
        with self._lock:
            for k in ("unavailable", "rate_limited", "lookup_down"):
                if k in toggles:
                    setattr(self, k, bool(toggles[k]))
            for k in ("success_rate", "base_latency_ms", "cost_paise"):
                if k in toggles and toggles[k] is not None:
                    setattr(self, k, type(getattr(self, k))(toggles[k]))
            return self.profile()

    def profile(self) -> dict:
        with self._lock:
            n = self.metrics["requests"]
            return {"provider_id": self.provider_id, "name": self.name, "success_rate_target": self.success_rate,
                    "base_latency_ms": self.base_latency_ms, "cost_paise": self.cost_paise,
                    "requests": n, "successes": self.metrics["successes"], "failures": self.metrics["failures"],
                    "observed_success_rate": round(self.metrics["successes"] * 100 / n, 1) if n else None,
                    "average_latency_ms": round(self.metrics["latency_total_ms"] / n, 1) if n else None,
                    "unavailable": self.unavailable, "rate_limited": self.rate_limited, "lookup_down": self.lookup_down,
                    "mode": "SIMULATED"}

    def reset(self) -> None:
        with self._lock:
            self._by_key.clear(); self._by_payment.clear(); self._refunds.clear(); self._scenario_hits.clear()
            self._ledger.clear()
            self.metrics.update(requests=0, successes=0, failures=0, latency_total_ms=0.0)
            self.unavailable = self.rate_limited = self.lookup_down = False
