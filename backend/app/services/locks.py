"""Database-backed named locks with expiry (used to stop scheduled jobs overlapping across workers)."""
from __future__ import annotations

import contextlib
import datetime as dt
import os
import uuid

from sqlalchemy import text

from app.db import session_scope

OWNER = f"{os.getpid()}-{uuid.uuid4().hex[:6]}"


def acquire(name: str, ttl_seconds: int = 300, owner: str | None = None) -> bool:
    owner = owner or OWNER
    with session_scope() as s:
        row = s.execute(text(
            """INSERT INTO job_locks(name, owner, locked_until) VALUES (:n, :o, now() + (:t || ' seconds')::interval)
               ON CONFLICT (name) DO UPDATE SET owner = EXCLUDED.owner, locked_until = EXCLUDED.locked_until
               WHERE job_locks.locked_until < now() RETURNING name"""), {"n": name, "o": owner, "t": str(ttl_seconds)}).first()
        return row is not None


def release(name: str, owner: str | None = None) -> None:
    with session_scope() as s:
        s.execute(text("DELETE FROM job_locks WHERE name=:n AND owner=:o"), {"n": name, "o": owner or OWNER})


@contextlib.contextmanager
def job_lock(name: str, ttl_seconds: int = 300):
    """Yields True if this process holds the lock, False if another run is active."""
    got = acquire(name, ttl_seconds)
    try:
        yield got
    finally:
        if got:
            release(name)
