"""Python bridge to the C++20 payment engine (the authority for validation, state transitions and refund arithmetic)."""
from __future__ import annotations

import json
import subprocess
import threading
from functools import lru_cache

from app.config import get_settings


class EngineError(RuntimeError):
    pass


class InvalidTransition(Exception):
    def __init__(self, current: str, new: str):
        super().__init__(f"transition {current} -> {new} is not allowed")
        self.current, self.new = current, new


class CoreEngine:
    """Spawns `payment-core` per call. Pure decisions (transition/validate) are cached because the C++ functions are pure."""

    def __init__(self, binary: str | None = None, timeout: float = 3.0):
        self.binary = binary or get_settings().core_binary
        self.timeout = timeout
        self._table: set[tuple[str, str]] | None = None
        self._lock = threading.Lock()

    def _run(self, *args) -> dict:
        try:
            proc = subprocess.run([self.binary, *map(str, args)], capture_output=True, text=True,
                                  timeout=self.timeout, check=False)
            return json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            raise EngineError(f"payment-core failed: {exc}") from exc

    def health(self) -> dict:
        return self._run("health")

    def validate_payment(self, amount_paise: int, currency: str, method: str) -> tuple[bool, str]:
        r = self._run("validate-payment", amount_paise, currency, method)
        return bool(r.get("valid")), str(r.get("message", ""))

    def transition_allowed(self, current: str, new: str) -> bool:
        return _cached_transition(self.binary, current, new, self.timeout)

    def assert_transition(self, current: str, new: str) -> None:
        if not self.transition_allowed(current, new):
            raise InvalidTransition(current, new)

    def retry_allowed(self, current: str, new: str) -> bool:
        return bool(self._run("retry", current, new).get("allowed"))

    def refund_check(self, paid: int, reserved: int, requested: int) -> dict:
        return self._run("refund-check", paid, reserved, requested)

    def status_after_refund(self, paid: int, refunded_total: int) -> str:
        return self._run("refund-status", paid, refunded_total)["status"]

    def transition_table(self) -> set[tuple[str, str]]:
        with self._lock:
            if self._table is None:
                self._table = {(a, b) for a, b in self._run("table")["transitions"]}
            return self._table


@lru_cache(maxsize=4096)
def _cached_transition(binary: str, current: str, new: str, timeout: float) -> bool:
    try:
        proc = subprocess.run([binary, "transition", current, new], capture_output=True, text=True,
                              timeout=timeout, check=False)
        return bool(json.loads(proc.stdout).get("allowed"))
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise EngineError(f"payment-core failed: {exc}") from exc


_engine: CoreEngine | None = None


def get_engine() -> CoreEngine:
    global _engine
    if _engine is None:
        _engine = CoreEngine()
    return _engine


def reset_engine() -> None:
    global _engine
    _engine = None
    _cached_transition.cache_clear()
