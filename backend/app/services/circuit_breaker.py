"""DB-backed circuit breaker shared by every worker/process (state lives in PostgreSQL, guarded by row locks).

CLOSED --(N consecutive infrastructure failures)--> OPEN --(cooldown elapsed)--> HALF_OPEN --probe ok--> CLOSED
                                                                                    └─probe fails──> OPEN
Only infrastructure faults (timeouts, 503, 429, connection errors) count. A card decline does not.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import EventType
from app.models import CircuitBreakerState
from app.services import events


def _state(session: Session, provider_id: str, lock: bool = True) -> CircuitBreakerState:
    session.execute(pg_insert(CircuitBreakerState).values(provider_id=provider_id).on_conflict_do_nothing())
    q = select(CircuitBreakerState).where(CircuitBreakerState.provider_id == provider_id)
    if lock:
        q = q.with_for_update()
    return session.scalars(q).one()


def _cooldown_elapsed(st: CircuitBreakerState, now: dt.datetime, cooldown: float) -> bool:
    return st.opened_at is not None and (now - st.opened_at).total_seconds() >= cooldown


def is_routable(session: Session, provider_id: str, now: dt.datetime | None = None) -> bool:
    """Read-only check used by routing (does not consume the half-open probe)."""
    s = get_settings()
    now = now or events.utcnow()
    st = _state(session, provider_id, lock=False)
    if st.state == "CLOSED":
        return True
    if st.state == "OPEN":
        return _cooldown_elapsed(st, now, s.circuit_cooldown_seconds)
    return st.half_open_in_flight == 0                      # HALF_OPEN: only if the probe slot is free


def allow_request(session: Session, provider_id: str, now: dt.datetime | None = None) -> bool:
    """Called immediately before a provider call. Acquires the single half-open probe slot when needed."""
    s = get_settings()
    now = now or events.utcnow()
    st = _state(session, provider_id)
    if st.state == "CLOSED":
        return True
    if st.state == "OPEN":
        if not _cooldown_elapsed(st, now, s.circuit_cooldown_seconds):
            return False
        st.state, st.half_open_in_flight, st.updated_at = "HALF_OPEN", 1, now
        return True
    if st.half_open_in_flight == 0:
        st.half_open_in_flight, st.updated_at = 1, now
        return True
    return False


def record_success(session: Session, provider_id: str, now: dt.datetime | None = None) -> None:
    now = now or events.utcnow()
    st = _state(session, provider_id)
    was = st.state
    st.state, st.consecutive_failures, st.half_open_in_flight, st.opened_at, st.updated_at = "CLOSED", 0, 0, None, now
    if was != "CLOSED":
        events.emit(session, EventType.CIRCUIT_CLOSED, "provider", provider_id, {"provider_id": provider_id})


def record_failure(session: Session, provider_id: str, now: dt.datetime | None = None) -> bool:
    """Returns True if this failure opened (or re-opened) the circuit."""
    s = get_settings()
    now = now or events.utcnow()
    st = _state(session, provider_id)
    st.last_failure_at, st.updated_at = now, now
    if st.state == "HALF_OPEN":                              # the probe failed
        st.state, st.opened_at, st.half_open_in_flight = "OPEN", now, 0
        events.emit(session, EventType.CIRCUIT_OPENED, "provider", provider_id, {"provider_id": provider_id, "reason": "half_open_probe_failed"})
        return True
    st.consecutive_failures += 1
    if st.state == "CLOSED" and st.consecutive_failures >= s.circuit_failure_threshold:
        st.state, st.opened_at, st.half_open_in_flight = "OPEN", now, 0
        events.emit(session, EventType.CIRCUIT_OPENED, "provider", provider_id,
                    {"provider_id": provider_id, "reason": "consecutive_failures", "failures": st.consecutive_failures})
        return True
    return False


def snapshot(session: Session, provider_id: str) -> dict:
    st = _state(session, provider_id, lock=False)
    return {"provider_id": provider_id, "state": st.state, "consecutive_failures": st.consecutive_failures,
            "opened_at": st.opened_at.isoformat() if st.opened_at else None}
