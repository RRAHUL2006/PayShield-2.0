"""PayShield 2.0 API. Versioned under /api/v1; the v1 paths (/api/...) remain as aliases so existing clients keep working."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import auth, ops, payments, providers, refunds, system, webhooks
from app.config import get_settings
from app.db import session_scope
from app.logging_setup import configure_logging, log, new_request_id, request_id_var
from app.security import rate_limit_check

logger = logging.getLogger("payshield.api")
RATE_LIMIT_EXEMPT = ("/health", "/ready", "/metrics", "/api/health", "/api/v1/health")

SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                    "Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    cfg = get_settings()
    cfg.validate_for_runtime()
    from app.agents import kb
    from app.services import events, reference_data
    events.register_default_consumers()
    with session_scope() as s:
        reference_data.seed_reference_data(s)
        reference_data.seed_users(s)
        kb.ingest(s)
    try:
        # Create the LangGraph checkpoint tables now. Its index build (CREATE INDEX CONCURRENTLY) waits for every open
        # transaction, so doing it lazily inside a request would block on that request's own transaction.
        from app.agents import graphs
        graphs.get_checkpointer()
    except Exception as exc:  # noqa: BLE001
        log(logger, logging.WARNING, "agent checkpoint store unavailable; refund agent disabled until restart", error=type(exc).__name__)
    log(logger, logging.INFO, "PayShield API started", env=cfg.env, sandbox=cfg.sandbox_mode)
    yield


def create_app() -> FastAPI:
    cfg = get_settings()
    app = FastAPI(title="PayShield 2.0", version="2.0.0", lifespan=lifespan,
                  description="Agentic, event-driven payment gateway. Execution is deterministic; AI advises; humans authorise money movement.",
                  docs_url=None if cfg.is_production else "/docs", redoc_url=None, openapi_url=None if cfg.is_production else "/openapi.json")
    app.add_middleware(CORSMiddleware, allow_origins=list(cfg.cors_origins), allow_credentials=False,
                       allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
                       allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-API-Key", "X-Request-ID"],
                       expose_headers=["X-Request-ID", "Retry-After"])

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id", "")[:64] or new_request_id()
        token = request_id_var.set(rid)
        started = time.perf_counter()
        path = request.url.path
        try:
            if not path.startswith(RATE_LIMIT_EXEMPT):
                ident = request.headers.get("x-api-key", "")[:16] or request.headers.get("authorization", "")[-24:] or (request.client.host if request.client else "anon")
                allowed, _ = rate_limit_check(f"api:{ident}", cfg.rate_limit_per_minute)
                if not allowed:
                    resp = JSONResponse({"detail": "Rate limit exceeded", "request_id": rid}, status_code=429, headers={"Retry-After": "60"})
                    resp.headers["X-Request-ID"] = rid
                    return resp
            response = await call_next(request)
        except Exception:  # noqa: BLE001 - never leak internals
            logger.exception("unhandled error", extra={"path": path})
            response = JSONResponse({"detail": "Internal server error", "request_id": rid}, status_code=500)
        response.headers["X-Request-ID"] = rid
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        log(logger, logging.INFO, "request", method=request.method, path=path, status=response.status_code,
            ms=round((time.perf_counter() - started) * 1000, 1))
        request_id_var.reset(token)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return JSONResponse({"detail": exc.detail, "request_id": request_id_var.get()}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        errors = [{"loc": [str(x) for x in e["loc"]], "msg": e["msg"]} for e in exc.errors()]          # no echo of submitted values
        return JSONResponse({"detail": "Validation failed", "errors": errors, "request_id": request_id_var.get()}, status_code=422)

    routers = [system.router, auth.router, payments.router, refunds.router, providers.router, webhooks.router, ops.router]
    for mod in ("agents", "simulator"):
        try:
            routers.append(__import__(f"app.api.{mod}", fromlist=["router"]).router)
        except ModuleNotFoundError as exc:
            if exc.name != f"app.api.{mod}":
                raise                                                   # a real import error inside the module must not be hidden
    for r in routers:
        app.include_router(r, prefix="/api/v1")
        app.include_router(r, prefix="/api", include_in_schema=False)       # v1-compatible alias
    app.include_router(system.router, include_in_schema=False)              # /health for load balancers & docker
    return app


app = create_app()
