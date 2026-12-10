"""Authentication (JWT + API keys), password hashing, RBAC and Redis-backed rate limiting."""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import hmac
import secrets
import time
from dataclasses import dataclass

import bcrypt
import jwt
from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import Role
from app.db import get_session
from app.models import ApiKey, User


# ───────── passwords ─────────
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt(rounds=max(4, min(int(os.getenv("BCRYPT_ROUNDS", "12")), 15)))).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode()[:72], hashed.encode())
    except ValueError:
        return False


# ───────── tokens ─────────
def create_access_token(user: User) -> str:
    s = get_settings()
    now = dt.datetime.now(dt.timezone.utc)
    return jwt.encode({"sub": str(user.id), "email": user.email, "role": user.role, "iat": now,
                       "exp": now + dt.timedelta(minutes=s.jwt_ttl_minutes)}, s.jwt_secret, algorithm="HS256")


def decode_token(token: str) -> dict:
    return jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})


# ───────── API keys ─────────
def generate_api_key() -> tuple[str, str, str]:
    """Returns (full_key, prefix, sha256_hash). The full key is shown once and never stored."""
    prefix = "psk_" + secrets.token_hex(4)
    full = f"{prefix}_{secrets.token_urlsafe(32)}"
    return full, prefix, hashlib.sha256(full.encode()).hexdigest()


# ───────── principal / RBAC ─────────
@dataclass(frozen=True)
class Principal:
    email: str
    role: str
    user_id: int | None = None
    approval_limit_paise: int | None = None
    kind: str = "user"          # user | api_key | system

    def has_role(self, *roles: str) -> bool:
        return self.role in roles


SYSTEM = Principal(email="system", role=Role.ADMIN, kind="system")

# Which roles may perform which permission. Enforced by the backend, never by the LLM.
PERMISSIONS: dict[str, tuple[str, ...]] = {
    "payments:read": Role.ALL,
    "payments:create": (Role.ADMIN, Role.OPERATOR),
    "payments:retry": (Role.ADMIN, Role.OPERATOR),
    "refunds:request": (Role.ADMIN, Role.OPERATOR),
    "refunds:approve": (Role.ADMIN, Role.APPROVER),
    "config:propose": (Role.ADMIN, Role.OPERATOR),
    "config:approve": (Role.ADMIN, Role.APPROVER),
    "webhooks:manage": (Role.ADMIN, Role.OPERATOR),
    "reconciliation:run": (Role.ADMIN, Role.OPERATOR),
    "reconciliation:resolve": (Role.ADMIN, Role.OPERATOR),
    "simulator:run": (Role.ADMIN, Role.OPERATOR),
    "agents:use": Role.ALL,
    "audit:read": (Role.ADMIN, Role.OPERATOR, Role.APPROVER),
    "admin": (Role.ADMIN,),
}


def can(principal: Principal, permission: str) -> bool:
    return principal.role in PERMISSIONS.get(permission, ())


def get_principal(request: Request, authorization: str | None = Header(default=None),
                  x_api_key: str | None = Header(default=None), session: Session = Depends(get_session)) -> Principal:
    if x_api_key:
        digest = hashlib.sha256(x_api_key.encode()).hexdigest()
        prefix = x_api_key.split("_")[0] + "_" + x_api_key.split("_")[1] if x_api_key.count("_") >= 2 else ""
        row = session.scalars(select(ApiKey).where(ApiKey.key_prefix == prefix, ApiKey.is_active.is_(True))).first()
        if row and hmac.compare_digest(row.key_hash, digest):
            row.last_used_at = dt.datetime.now(dt.timezone.utc)
            return Principal(email=f"apikey:{row.name}", role=row.role, kind="api_key")
        raise HTTPException(status_code=401, detail="Invalid API key")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = decode_token(authorization[7:])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"})
    user = session.get(User, int(claims["sub"]))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Account disabled")
    request.state.principal_email = user.email
    return Principal(email=user.email, role=user.role, user_id=user.id, approval_limit_paise=user.approval_limit_paise)


def require(permission: str):
    def dep(principal: Principal = Depends(get_principal)) -> Principal:
        if not can(principal, permission):
            raise HTTPException(status_code=403, detail=f"Role {principal.role} lacks permission '{permission}'")
        return principal
    return dep


# ───────── rate limiting ─────────
_local_hits: dict[str, list[float]] = {}


def rate_limit_check(identity: str, limit: int, window: int = 60) -> tuple[bool, int]:
    """Fixed-window counter in Redis; falls back to a per-process sliding window if Redis is down (fail-safe, not fail-open)."""
    s = get_settings()
    try:
        from redis import Redis
        r = Redis.from_url(s.redis_url, socket_connect_timeout=0.3, socket_timeout=0.3)
        bucket = int(time.time() // window)
        key = f"payshield:rl:{identity}:{bucket}"
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, window + 5)
        count = int(pipe.execute()[0])
        return count <= limit, max(limit - count, 0)
    except Exception:  # noqa: BLE001
        now = time.time()
        hits = [t for t in _local_hits.get(identity, []) if now - t < window]
        hits.append(now)
        _local_hits[identity] = hits
        return len(hits) <= limit, max(limit - len(hits), 0)
