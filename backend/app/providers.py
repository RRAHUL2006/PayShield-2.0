"""Provider adapter layer.

The orchestrator talks to providers only through `ProviderAdapter`. Adapters translate transport behaviour into
*safety-relevant* exceptions:

* `ProviderNotExecuted` – the provider definitely did NOT process the request (connect failure, 503, 429, 422).
  Retrying / failing over is safe.
* `ProviderTimeout`     – the request may or may not have been processed (read timeout, 5xx other than 503, reset).
  NEVER retry blindly or fail over: look the payment up first.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

import httpx

from app.provider_sim_core import SimConnectionError, SimError, SimProvider, SimTimeout


class ProviderError(Exception):
    pass


class ProviderTimeout(ProviderError):
    """Outcome unknown."""


class ProviderNotExecuted(ProviderError):
    def __init__(self, code: str, detail: str = "", retry_after: float | None = None):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.retry_after = code, detail, retry_after


class ProviderLookupError(ProviderError):
    """The provider could not answer a status query."""


@dataclass
class ChargeResult:
    payment_id: str
    status: str                      # SUCCESS | FAILED
    provider_reference: str | None
    failure_code: str | None
    latency_ms: float
    duplicate: bool = False
    amount_paise: int | None = None
    currency: str | None = None
    raw: dict | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "ChargeResult":
        return cls(payment_id=d["payment_id"], status=d["status"], provider_reference=d.get("provider_reference"),
                   failure_code=d.get("failure_code"), latency_ms=float(d.get("observed_latency_ms") or 0),
                   duplicate=bool(d.get("duplicate_request")), amount_paise=d.get("amount_paise"),
                   currency=d.get("currency"), raw=d)


@dataclass
class RefundResult:
    status: str                      # SUCCESS | FAILED
    provider_refund_reference: str | None
    failure_code: str | None
    duplicate: bool = False


class ProviderAdapter:
    provider_id: str

    def charge(self, *, payment_id: str, idempotency_key: str, amount_paise: int, currency: str, method: str,
               scenario: str | None = None, outcome: str | None = None, failure_code: str | None = None,
               timeout: float = 2.0, request_id: str | None = None) -> ChargeResult: raise NotImplementedError
    def lookup(self, payment_id: str, timeout: float = 2.0) -> ChargeResult | None: raise NotImplementedError
    def refund(self, *, refund_key: str, payment_id: str, amount_paise: int, scenario: str | None = None,
               timeout: float = 2.0) -> RefundResult: raise NotImplementedError
    def lookup_refund(self, refund_key: str, timeout: float = 2.0) -> RefundResult | None: raise NotImplementedError
    def list_transactions(self, timeout: float = 5.0) -> list[dict]: raise NotImplementedError
    def health(self, timeout: float = 1.5) -> dict: raise NotImplementedError


class InProcessAdapter(ProviderAdapter):
    """Adapter over a `SimProvider` object – no network, used by unit tests and the in-process traffic simulator."""

    def __init__(self, sim: SimProvider):
        self.sim = sim
        self.provider_id = sim.provider_id

    def charge(self, *, payment_id, idempotency_key, amount_paise, currency, method, scenario=None, outcome=None,
               failure_code=None, timeout=2.0, request_id=None):
        try:
            return ChargeResult.from_dict(self.sim.charge({
                "payment_id": payment_id, "idempotency_key": idempotency_key, "amount_paise": amount_paise,
                "currency": currency, "method": method, "scenario": scenario, "outcome": outcome,
                "failure_code": failure_code}))
        except SimTimeout as exc:
            raise ProviderTimeout("simulated read timeout") from exc
        except SimConnectionError as exc:
            raise ProviderNotExecuted("NETWORK_ERROR", "simulated connection failure") from exc
        except SimError as exc:
            raise _map_status(exc.status, exc.code, exc.detail) from exc

    def lookup(self, payment_id, timeout=2.0):
        try:
            rec = self.sim.lookup(payment_id)
        except SimError as exc:
            raise ProviderLookupError(str(exc)) from exc
        return ChargeResult.from_dict(rec) if rec else None

    def refund(self, *, refund_key, payment_id, amount_paise, scenario=None, timeout=2.0):
        try:
            r = self.sim.refund({"refund_key": refund_key, "payment_id": payment_id, "amount_paise": amount_paise,
                                 "scenario": scenario})
        except SimTimeout as exc:
            raise ProviderTimeout("simulated refund timeout") from exc
        except SimError as exc:
            raise _map_status(exc.status, exc.code, exc.detail) from exc
        return RefundResult(r["status"], r.get("provider_refund_reference"), r.get("failure_code"), bool(r.get("duplicate_request")))

    def lookup_refund(self, refund_key, timeout=2.0):
        try:
            r = self.sim.lookup_refund(refund_key)
        except SimError as exc:
            raise ProviderLookupError(str(exc)) from exc
        return RefundResult(r["status"], r.get("provider_refund_reference"), r.get("failure_code")) if r else None

    def list_transactions(self, timeout=5.0):
        try:
            return self.sim.list_transactions()
        except SimError as exc:
            raise ProviderLookupError(str(exc)) from exc

    def health(self, timeout=1.5):
        if self.sim.unavailable:
            raise ProviderLookupError("provider unavailable")
        return {"status": "ok", "provider_id": self.provider_id}


def _map_status(status: int, code: str, detail: str = "") -> ProviderError:
    if status == 429:
        return ProviderNotExecuted("RATE_LIMIT", detail)
    if status == 503:
        return ProviderNotExecuted("PROVIDER_UNAVAILABLE", detail)
    if status in (400, 422):
        return ProviderNotExecuted(code if code else "INVALID_REQUEST", detail)
    # any other 5xx: the provider may have started processing
    return ProviderTimeout(f"HTTP {status}: {detail}")


class HttpProviderAdapter(ProviderAdapter):
    def __init__(self, provider_id: str, base_url: str):
        self.provider_id = provider_id
        self.base_url = base_url.rstrip("/")

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, trust_env=False)

    def charge(self, *, payment_id, idempotency_key, amount_paise, currency, method, scenario=None, outcome=None,
               failure_code=None, timeout=2.0, request_id=None):
        body = {"payment_id": payment_id, "idempotency_key": idempotency_key, "amount_paise": amount_paise,
                "currency": currency, "method": method, "scenario": scenario, "outcome": outcome, "failure_code": failure_code}
        headers = {"Idempotency-Key": idempotency_key}
        if request_id:
            headers["X-Request-ID"] = request_id
        try:
            with self._client(timeout) as c:
                r = c.post(f"{self.base_url}/charges", json=body, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderNotExecuted("NETWORK_ERROR", str(exc)[:200]) from exc
        except httpx.HTTPError as exc:       # read timeout, protocol error, connection reset after send
            raise ProviderTimeout(str(exc)[:200]) from exc
        if r.status_code == 200:
            return ChargeResult.from_dict(r.json())
        detail = _detail(r)
        raise _map_status(r.status_code, detail.get("code", ""), detail.get("detail", ""))

    def lookup(self, payment_id, timeout=2.0):
        try:
            with self._client(timeout) as c:
                r = c.get(f"{self.base_url}/charges/{payment_id}")
        except httpx.HTTPError as exc:
            raise ProviderLookupError(str(exc)[:200]) from exc
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ProviderLookupError(f"HTTP {r.status_code}")
        return ChargeResult.from_dict(r.json())

    def refund(self, *, refund_key, payment_id, amount_paise, scenario=None, timeout=2.0):
        body = {"refund_key": refund_key, "payment_id": payment_id, "amount_paise": amount_paise, "scenario": scenario}
        try:
            with self._client(timeout) as c:
                r = c.post(f"{self.base_url}/refunds", json=body, headers={"Idempotency-Key": refund_key})
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderNotExecuted("NETWORK_ERROR", str(exc)[:200]) from exc
        except httpx.HTTPError as exc:
            raise ProviderTimeout(str(exc)[:200]) from exc
        if r.status_code == 200:
            d = r.json()
            return RefundResult(d["status"], d.get("provider_refund_reference"), d.get("failure_code"), bool(d.get("duplicate_request")))
        detail = _detail(r)
        raise _map_status(r.status_code, detail.get("code", ""), detail.get("detail", ""))

    def lookup_refund(self, refund_key, timeout=2.0):
        try:
            with self._client(timeout) as c:
                r = c.get(f"{self.base_url}/refunds/{refund_key}")
        except httpx.HTTPError as exc:
            raise ProviderLookupError(str(exc)[:200]) from exc
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ProviderLookupError(f"HTTP {r.status_code}")
        d = r.json()
        return RefundResult(d["status"], d.get("provider_refund_reference"), d.get("failure_code"))

    def list_transactions(self, timeout=5.0):
        try:
            with self._client(timeout) as c:
                r = c.get(f"{self.base_url}/transactions")
                r.raise_for_status()
                return r.json()["transactions"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise ProviderLookupError(str(exc)[:200]) from exc

    def health(self, timeout=1.5):
        try:
            with self._client(timeout) as c:
                r = c.get(f"{self.base_url}/health")
                r.raise_for_status()
                return r.json()
        except httpx.HTTPError as exc:
            raise ProviderLookupError(str(exc)[:200]) from exc


def _detail(r: httpx.Response) -> dict:
    try:
        d = r.json().get("detail", {})
        return d if isinstance(d, dict) else {"detail": str(d)}
    except ValueError:
        return {}


class ProviderRegistry:
    """provider_id -> adapter. Tests inject in-process adapters; production builds HTTP adapters from the DB."""

    def __init__(self, adapters: dict[str, ProviderAdapter] | None = None):
        self._adapters = dict(adapters or {})
        self._lock = threading.Lock()

    def get(self, provider_id: str) -> ProviderAdapter:
        with self._lock:
            adapter = self._adapters.get(provider_id)
        if adapter is None:
            raise KeyError(f"no adapter registered for provider {provider_id!r}")
        return adapter

    def register(self, adapter: ProviderAdapter) -> None:
        with self._lock:
            self._adapters[adapter.provider_id] = adapter

    def ids(self) -> list[str]:
        return sorted(self._adapters)


_registry: ProviderRegistry | None = None


def get_registry() -> ProviderRegistry:
    """Default registry: HTTP adapters for every provider row in the DB."""
    global _registry
    if _registry is None:
        from app.db import session_scope
        from app.models import Provider
        from sqlalchemy import select
        reg = ProviderRegistry()
        with session_scope() as s:
            for p in s.scalars(select(Provider)):
                reg.register(HttpProviderAdapter(p.provider_id, p.base_url))
        _registry = reg
    return _registry


def set_registry(reg: ProviderRegistry | None) -> None:
    global _registry
    _registry = reg
