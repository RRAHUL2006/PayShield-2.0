"""Idempotent seeding of providers, routing policy, settings and (optionally, dev only) demo users."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import Role, Strategy
from app.models import CircuitBreakerState, Provider, RoutingPolicy, SystemSetting

DEFAULT_SETTINGS = {
    "reconciliation.policy": {"auto_resolve_pending_to_succeeded": True, "auto_resolve_failed_to_succeeded": False,
                               "amount_tolerance_paise": 0, "settlement_fee_tolerance_paise": 1},
    "approvals.policy": {"ttl_minutes": 1440, "refund_requires_approval": True, "four_eyes": True},
}


def seed_reference_data(session: Session) -> None:
    s = get_settings()
    all_methods = ["UPI", "Card", "Net Banking", "Wallet"]
    providers = [
        dict(provider_id="alpha", name="Provider Alpha", base_url=s.provider_alpha_url, cost_paise=150, base_latency_ms=250,
             target_success_rate=98, supported_currencies=["INR", "USD", "EUR"], supported_methods=all_methods),
        dict(provider_id="beta", name="Provider Beta", base_url=s.provider_beta_url, cost_paise=110, base_latency_ms=120,
             target_success_rate=95, supported_currencies=["INR", "USD"], supported_methods=all_methods),
        dict(provider_id="gamma", name="Provider Gamma", base_url=s.provider_gamma_url, cost_paise=80, base_latency_ms=180,
             target_success_rate=90, supported_currencies=["INR"], supported_methods=["UPI", "Card", "Net Banking"]),
    ]
    for p in providers:
        session.execute(pg_insert(Provider).values(**p).on_conflict_do_nothing(index_elements=["provider_id"]))
        session.execute(pg_insert(CircuitBreakerState).values(provider_id=p["provider_id"]).on_conflict_do_nothing())
    if session.scalars(select(RoutingPolicy)).first() is None:
        session.add(RoutingPolicy(name="default-balanced", strategy=Strategy.BALANCED, active=True, version=1,
                                  weights={"reliability": 0.5, "speed": 0.3, "cost": 0.2}))
    for key, value in DEFAULT_SETTINGS.items():
        session.execute(pg_insert(SystemSetting).values(key=key, value=value).on_conflict_do_nothing())


def seed_users(session: Session) -> None:
    """Bootstrap admin from env; demo users only when SEED_DEMO_USERS=true (never in production)."""
    from app.security import hash_password
    from app.models import User
    s = get_settings()
    wanted = []
    if s.bootstrap_admin_email and s.bootstrap_admin_password:
        wanted.append((s.bootstrap_admin_email, s.bootstrap_admin_password, Role.ADMIN, None))
    if s.seed_demo_users and not s.is_production:
        wanted += [("admin@demo.example.com", "Admin#12345", Role.ADMIN, None),
                   ("operator@demo.example.com", "Operator#12345", Role.OPERATOR, None),
                   ("approver@demo.example.com", "Approver#12345", Role.APPROVER, 5_000_000),
                   ("viewer@demo.example.com", "Viewer#12345", Role.VIEWER, None)]
    for email, pw, role, limit in wanted:
        if session.scalars(select(User).where(User.email == email)).first() is None:
            session.add(User(email=email, full_name=email.split("@")[0].title(), password_hash=hash_password(pw),
                             role=role, approval_limit_paise=limit))
