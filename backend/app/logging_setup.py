"""Structured JSON logging with a request/trace id carried through HTTP, Celery and provider calls."""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time
import uuid

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_SECRET = re.compile(r"(?i)(api[_-]?key|authorization|password|secret|token)(\"?\s*[:=]\s*\"?)([^\s\",}]+)")
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def scrub(text: str) -> str:
    text = _SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    return _CARD.sub("[CARD-REDACTED]", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
                   "level": record.levelname, "logger": record.name, "msg": scrub(record.getMessage()),
                   "request_id": request_id_var.get()}
        extra = getattr(record, "ctx", None)
        if extra:
            payload.update({k: scrub(v) if isinstance(v, str) else v for k, v in extra.items()})
        if record.exc_info:
            payload["exc"] = scrub(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    if any(getattr(h, "_payshield", False) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler._payshield = True  # type: ignore[attr-defined]
    root.handlers = [handler]
    root.setLevel(level)
    logging.getLogger("uvicorn.access").handlers = []


def log(logger: logging.Logger, level: int, msg: str, **ctx) -> None:
    logger.log(level, msg, extra={"ctx": ctx})
