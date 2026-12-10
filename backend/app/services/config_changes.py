"""Configuration that affects money flow (routing policy) changes only through a human-approved request."""
from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.constants import ApprovalKind, Strategy
from app.models import ApprovalRequest, RoutingPolicy
from app.services import approvals
from app.services.audit import record_audit

WEIGHT_KEYS = {"reliability", "speed", "cost"}


class InvalidConfig(ValueError):
    pass


def validate_routing(strategy: str, weights: dict | None) -> dict:
    if strategy not in (Strategy.RELIABILITY, Strategy.SPEED, Strategy.COST, Strategy.BALANCED, Strategy.ADAPTIVE):
        raise InvalidConfig(f"unknown strategy {strategy!r}")
    weights = weights or {}
    if set(weights) - WEIGHT_KEYS or any((not isinstance(v, (int, float))) or v < 0 for v in weights.values()):
        raise InvalidConfig("weights may only contain non-negative numbers for reliability, speed, cost")
    if weights and abs(sum(weights.values()) - 1.0) > 0.001:
        raise InvalidConfig("weights must sum to 1.0")
    return {"strategy": strategy, "weights": weights}


def propose_routing_policy(session: Session, *, strategy: str, weights: dict | None, requested_by: str, reason: str = "") -> ApprovalRequest:
    params = validate_routing(strategy, weights)
    ap = approvals.create_request(session, kind=ApprovalKind.CONFIG_CHANGE, entity_type="routing_policy", entity_id="active",
                                  params={**params, "reason": reason[:300]}, amount_paise=None, requested_by=requested_by,
                                  scope="config:routing_policy")
    record_audit(session, "CONFIG_CHANGE_PROPOSED", "routing_policy", "active", params, actor=requested_by)
    return ap


def apply(session: Session, req: ApprovalRequest, *, actor: str) -> None:
    if req.entity_type != "routing_policy":
        return
    params = validate_routing(req.params["strategy"], req.params.get("weights"))
    approvals.assert_executable(req, {k: req.params[k] for k in req.params})       # hash re-check at execution time
    version = int(session.scalar(select(func.coalesce(func.max(RoutingPolicy.version), 0))) or 0) + 1
    session.execute(update(RoutingPolicy).values(active=False))
    session.add(RoutingPolicy(name=f"policy-v{version}", strategy=params["strategy"], weights=params["weights"], active=True,
                              version=version, created_by=actor))
    req.execution_status = "EXECUTED"
    record_audit(session, "CONFIG_CHANGE_APPLIED", "routing_policy", f"v{version}", params, actor=actor)
