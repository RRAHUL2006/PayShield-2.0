from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from fastapi import HTTPException
from sqlalchemy import inspect


def row(obj: Any, exclude: tuple[str, ...] = ()) -> dict:
    """ORM object -> plain dict (column values only). Secrets must be excluded by the caller."""
    out = {}
    for c in inspect(obj).mapper.column_attrs:
        if c.key in exclude:
            continue
        v = getattr(obj, c.key)
        out[c.key] = str(v) if isinstance(v, uuid.UUID) else v
    return out


def clamp_limit(limit: int, maximum: int = 1000) -> int:
    return max(1, min(limit, maximum))


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{what} not found")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)
