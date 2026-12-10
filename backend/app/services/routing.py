"""Deterministic provider scoring and selection. The LLM may *explain* these decisions; it can never change them."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import Strategy
from app.models import CircuitBreakerState, PaymentAttempt, Provider, RoutingPolicy
from app.services import circuit_breaker, events
from app.services.failures import INFRASTRUCTURE_CATEGORIES

DEFAULT_WEIGHTS = {"reliability": 0.5, "speed": 0.3, "cost": 0.2}
PRIOR_STRENGTH = 10          # pseudo-observations of the provider's configured target (Bayesian smoothing)
RECENT_WINDOW = 20
ADAPTIVE_PENALTY_PER_POINT = 0.015


class NoProviderAvailable(Exception):
    def __init__(self, excluded: list[dict]):
        super().__init__("no eligible payment provider is available")
        self.excluded = excluded


@dataclass
class ProviderStats:
    provider_id: str
    name: str
    success_rate: float          # percent 0..100
    latency_ms: float
    cost_paise: float
    available: bool = True
    trend_delta: float = 0.0     # recent minus older success rate in percentage points (negative = deteriorating)
    samples: int = 0
    extra: dict = field(default_factory=dict)


def _norm_high(v: float, lo: float, hi: float) -> float:
    return 1.0 if hi == lo else (v - lo) / (hi - lo)


def _norm_low(v: float, lo: float, hi: float) -> float:
    return 1.0 if hi == lo else (hi - v) / (hi - lo)


def score_providers(stats: list[ProviderStats], strategy: str, weights: dict | None = None) -> list[dict]:
    """Pure function. Same inputs => same ranking, always. Ties break on provider_id."""
    if strategy not in Strategy.ALL:
        raise ValueError(f"unknown strategy {strategy!r}")
    if not stats:
        return []
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    r_lo, r_hi = min(p.success_rate for p in stats), max(p.success_rate for p in stats)
    l_lo, l_hi = min(p.latency_ms for p in stats), max(p.latency_ms for p in stats)
    c_lo, c_hi = min(p.cost_paise for p in stats), max(p.cost_paise for p in stats)
    rows = []
    for p in stats:
        rel, spd, cheap = _norm_high(p.success_rate, r_lo, r_hi), _norm_low(p.latency_ms, l_lo, l_hi), _norm_low(p.cost_paise, c_lo, c_hi)
        composite = w["reliability"] * rel + w["speed"] * spd + w["cost"] * cheap
        penalty = ADAPTIVE_PENALTY_PER_POINT * max(0.0, -p.trend_delta) if strategy == Strategy.ADAPTIVE else 0.0
        score = {Strategy.RELIABILITY: rel, Strategy.SPEED: spd, Strategy.COST: cheap,
                 Strategy.BALANCED: composite, Strategy.ADAPTIVE: composite - penalty}[strategy]
        rows.append({"provider_id": p.provider_id, "name": p.name, "success_rate": round(p.success_rate, 2),
                     "latency_ms": round(p.latency_ms, 1), "cost_paise": p.cost_paise, "trend_delta": round(p.trend_delta, 2),
                     "components": {"reliability": round(rel, 4), "speed": round(spd, 4), "cost": round(cheap, 4)},
                     "penalty": round(penalty, 4), "score": round(score, 4)})
    tie = {Strategy.RELIABILITY: lambda r: (-r["success_rate"], r["latency_ms"], r["cost_paise"]),
           Strategy.SPEED: lambda r: (r["latency_ms"], -r["success_rate"], r["cost_paise"]),
           Strategy.COST: lambda r: (r["cost_paise"], -r["success_rate"], r["latency_ms"])}
    if strategy in tie:
        rows.sort(key=lambda r: (*tie[strategy](r), r["provider_id"]))
    else:
        rows.sort(key=lambda r: (-r["score"], -r["success_rate"], r["provider_id"]))
    return rows


def explain(strategy: str, ranking: list[dict], weights: dict | None = None) -> str:
    if not ranking:
        return "No eligible provider."
    top = ranking[0]
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    text = {Strategy.RELIABILITY: "highest success rate",
            Strategy.SPEED: "lowest average latency",
            Strategy.COST: "lowest transaction cost",
            Strategy.BALANCED: f"best weighted score ({int(w['reliability']*100)}% reliability, {int(w['speed']*100)}% speed, {int(w['cost']*100)}% cost; each dimension normalised across eligible providers)",
            Strategy.ADAPTIVE: "best balanced score after penalising providers whose recent success rate is deteriorating"}[strategy]
    return (f"{top['name']} was selected under the '{strategy}' strategy because it has the {text}: "
            f"success {top['success_rate']}%, latency {top['latency_ms']} ms, cost {top['cost_paise']} paise.")


def active_policy(session: Session) -> tuple[str, dict, int]:
    pol = session.scalars(select(RoutingPolicy).where(RoutingPolicy.active.is_(True))).first()
    if pol is None:
        return Strategy.BALANCED, dict(DEFAULT_WEIGHTS), 0
    return pol.strategy, {**DEFAULT_WEIGHTS, **(pol.weights or {})}, pol.version


def compute_stats(session: Session, provider: Provider, available: bool) -> ProviderStats:
    rows = session.execute(
        select(PaymentAttempt.status, PaymentAttempt.failure_category, PaymentAttempt.latency_ms)
        .where(PaymentAttempt.provider_id == provider.provider_id, PaymentAttempt.finished_at.is_not(None))
        .order_by(PaymentAttempt.finished_at.desc()).limit(200)).all()

    def outcome(status, category):          # 1 success / 0 infra failure / None business decline (ignored)
        if status == "SUCCEEDED":
            return 1
        if status == "UNKNOWN" or category in INFRASTRUCTURE_CATEGORIES:
            return 0
        return None
    obs = [(outcome(r.status, r.failure_category), r.latency_ms) for r in rows]
    scored = [o for o, _ in obs if o is not None]
    prior = float(provider.target_success_rate) / 100.0
    rate = (sum(scored) + prior * PRIOR_STRENGTH) / (len(scored) + PRIOR_STRENGTH) * 100
    lat = [l for _, l in obs if l is not None]
    latency = (sum(lat) + provider.base_latency_ms * PRIOR_STRENGTH) / (len(lat) + PRIOR_STRENGTH)
    recent, older = scored[:RECENT_WINDOW], scored[RECENT_WINDOW:RECENT_WINDOW * 2]
    trend = 0.0
    if len(recent) >= 5 and len(older) >= 5:
        trend = (sum(recent) / len(recent) - sum(older) / len(older)) * 100
    return ProviderStats(provider.provider_id, provider.name, rate, latency, float(provider.cost_paise), available,
                         trend, len(scored))


def gather_candidates(session: Session, *, currency: str, method: str, exclude=(), now: dt.datetime | None = None
                      ) -> tuple[list[ProviderStats], list[dict]]:
    now = now or events.utcnow()
    candidates, excluded = [], []
    for p in session.scalars(select(Provider).order_by(Provider.provider_id)):
        reason = None
        if not p.enabled:
            reason = "disabled"
        elif currency not in (p.supported_currencies or []):
            reason = f"currency {currency} not supported"
        elif method not in (p.supported_methods or []):
            reason = f"method {method} not supported"
        elif p.provider_id in exclude:
            reason = "excluded for this attempt (previous failure)"
        elif not circuit_breaker.is_routable(session, p.provider_id, now):
            reason = "circuit breaker open"
        if reason:
            excluded.append({"provider_id": p.provider_id, "reason": reason})
        else:
            candidates.append(compute_stats(session, p, True))
    return candidates, excluded


def select_provider(session: Session, *, amount_paise: int, currency: str, method: str, strategy: str | None = None,
                    exclude=(), now: dt.datetime | None = None) -> dict:
    pol_strategy, weights, version = active_policy(session)
    strategy = strategy or pol_strategy
    candidates, excluded = gather_candidates(session, currency=currency, method=method, exclude=exclude, now=now)
    if not candidates and exclude:           # last resort: if only the failed provider remains, allow it
        candidates, excluded2 = gather_candidates(session, currency=currency, method=method, exclude=(), now=now)
        excluded = [e for e in excluded2]
    if not candidates:
        raise NoProviderAvailable(excluded)
    ranking = score_providers(candidates, strategy, weights)
    return {"strategy": strategy, "selected": ranking[0]["provider_id"], "ranking": ranking, "excluded": excluded,
            "weights": weights, "policy_version": version, "explanation": explain(strategy, ranking, weights)}
