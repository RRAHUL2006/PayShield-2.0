from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import Role
from app.db import get_session
from app.models import ApiKey, User
from app.security import (Principal, create_access_token, generate_api_key, get_principal, hash_password, rate_limit_check,
                          require, verify_password)
from app.services.audit import record_audit

router = APIRouter(tags=["auth"])
_DUMMY_HASH = hash_password("dummy-password-for-timing")


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


@router.post("/auth/login")
def login(body: LoginIn, request: Request, session: Session = Depends(get_session)):
    s = get_settings()
    ip = request.client.host if request.client else "unknown"
    allowed, _ = rate_limit_check(f"login:{ip}:{body.email.lower()}", s.auth_rate_limit_per_minute)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many login attempts; try again in a minute", headers={"Retry-After": "60"})
    user = session.scalars(select(User).where(User.email == body.email.lower())).first()
    ok = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)     # same cost whether or not the user exists
    if not (user and ok and user.is_active):
        record_audit(session, "LOGIN_FAILED", "user", body.email.lower(), {"ip": ip}, actor="anonymous")
        session.commit()
        raise HTTPException(status_code=401, detail="Invalid email or password")
    user.last_login_at = dt.datetime.now(dt.timezone.utc)
    record_audit(session, "LOGIN_SUCCESS", "user", user.email, {"ip": ip}, actor=user.email, role=user.role)
    return {"access_token": create_access_token(user), "token_type": "bearer", "expires_in": s.jwt_ttl_minutes * 60,
            "user": {"email": user.email, "full_name": user.full_name, "role": user.role, "approval_limit_paise": user.approval_limit_paise}}


@router.get("/auth/me")
def me(p: Principal = Depends(get_principal)):
    return {"email": p.email, "role": p.role, "kind": p.kind, "approval_limit_paise": p.approval_limit_paise}


class UserIn(BaseModel):
    email: EmailStr
    full_name: str = Field(default="", max_length=120)
    password: str = Field(min_length=10, max_length=200)
    role: str = Field(pattern="^(ADMIN|OPERATOR|APPROVER|VIEWER)$")
    approval_limit_paise: int | None = Field(default=None, ge=0)


@router.get("/users")
def list_users(session: Session = Depends(get_session), _: Principal = Depends(require("admin"))):
    return [{"id": u.id, "email": u.email, "full_name": u.full_name, "role": u.role, "is_active": u.is_active,
             "approval_limit_paise": u.approval_limit_paise, "last_login_at": u.last_login_at} for u in session.scalars(select(User).order_by(User.id))]


@router.post("/users", status_code=201)
def create_user(body: UserIn, session: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    if session.scalars(select(User).where(User.email == body.email.lower())).first():
        raise HTTPException(status_code=409, detail="A user with that email already exists")
    u = User(email=body.email.lower(), full_name=body.full_name, password_hash=hash_password(body.password), role=body.role,
             approval_limit_paise=body.approval_limit_paise)
    session.add(u)
    session.flush()
    record_audit(session, "USER_CREATED", "user", u.email, {"role": u.role}, actor=p.email, role=p.role)
    return {"id": u.id, "email": u.email, "role": u.role}


@router.post("/users/{user_id}/deactivate")
def deactivate_user(user_id: int, session: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    u = session.get(User, user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    if u.email == p.email:
        raise HTTPException(status_code=409, detail="You cannot deactivate your own account")
    u.is_active = False
    record_audit(session, "USER_DEACTIVATED", "user", u.email, {}, actor=p.email, role=p.role)
    return {"id": u.id, "is_active": False}


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    role: str = Field(default=Role.OPERATOR, pattern="^(ADMIN|OPERATOR|APPROVER|VIEWER)$")


@router.post("/auth/api-keys", status_code=201)
def create_api_key(body: ApiKeyIn, session: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    full, prefix, digest = generate_api_key()
    session.add(ApiKey(name=body.name, key_prefix=prefix, key_hash=digest, role=body.role, created_by=p.email))
    record_audit(session, "API_KEY_CREATED", "api_key", prefix, {"name": body.name, "role": body.role}, actor=p.email, role=p.role)
    return {"api_key": full, "prefix": prefix, "role": body.role, "warning": "Copy the key now; it is shown only once."}


@router.get("/auth/api-keys")
def list_api_keys(session: Session = Depends(get_session), _: Principal = Depends(require("admin"))):
    return [{"id": k.id, "name": k.name, "prefix": k.key_prefix, "role": k.role, "is_active": k.is_active, "last_used_at": k.last_used_at,
             "created_at": k.created_at} for k in session.scalars(select(ApiKey).order_by(ApiKey.id.desc()))]


@router.delete("/auth/api-keys/{key_id}")
def revoke_api_key(key_id: int, session: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    k = session.get(ApiKey, key_id)
    if not k:
        raise HTTPException(status_code=404, detail="API key not found")
    k.is_active = False
    record_audit(session, "API_KEY_REVOKED", "api_key", k.key_prefix, {}, actor=p.email, role=p.role)
    return {"id": k.id, "is_active": False}
