import csv
import io
import json
import os
import subprocess
import uuid
import random
import asyncio
import hashlib
import hmac
import ipaddress
import socket
from urllib.parse import urlparse
from contextlib import asynccontextmanager
from datetime import date

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from fastapi import FastAPI, Header, HTTPException, Query, Response, Request
import httpx
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from redis import Redis

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://minipay:minipay_dev_password@localhost:5432/minipay")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")
PROVIDER_URL = os.getenv("PROVIDER_URL", "http://provider-simulator:8100")
PROVIDER_TIMEOUT_SECONDS = float(os.getenv("PROVIDER_TIMEOUT_SECONDS", "2.0"))
PROVIDERS = {
    "alpha": {"name": "Provider Alpha", "url": os.getenv("PROVIDER_ALPHA_URL", "http://provider-simulator:8100")},
    "beta": {"name": "Provider Beta", "url": os.getenv("PROVIDER_BETA_URL", "http://provider-beta:8100")},
    "gamma": {"name": "Provider Gamma", "url": os.getenv("PROVIDER_GAMMA_URL", "http://provider-gamma:8100")},
}


def db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def record_audit(conn, action, entity_type, entity_id=None, details=None, actor="merchant-admin"):
    """Record an operational action in the append-only demo audit log."""
    conn.execute(
        """INSERT INTO audit_logs(actor, action, entity_type, entity_id, details)
           VALUES (%s, %s, %s, %s, %s)""",
        (actor, action, entity_type, str(entity_id) if entity_id is not None else None,
         Jsonb(details or {}))
    )


def core(*args):
    try:
        result = subprocess.run(["/usr/local/bin/payment-core", *map(str, args)], check=True,
                                capture_output=True, text=True, timeout=3)
        return json.loads(result.stdout)
    except (subprocess.SubprocessError, FileNotFoundError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"C++ payment core error: {exc}") from exc


def ensure_phase1_schema():
    """Additive migration: safe for existing databases and existing payment rows."""
    statements = [
        """CREATE TABLE IF NOT EXISTS payment_events (
            id BIGSERIAL PRIMARY KEY,
            payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
            event_type VARCHAR(60) NOT NULL,
            previous_status VARCHAR(20), new_status VARCHAR(20),
            event_data JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        "CREATE INDEX IF NOT EXISTS idx_payment_events_payment_created ON payment_events(payment_id, created_at DESC)",
        """CREATE TABLE IF NOT EXISTS failure_reasons (
            id BIGSERIAL PRIMARY KEY,
            payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
            failure_code VARCHAR(80) NOT NULL, category VARCHAR(60) NOT NULL,
            description TEXT NOT NULL, retryable BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        "CREATE INDEX IF NOT EXISTS idx_failure_reasons_category ON failure_reasons(category)",
    ]
    with db() as conn:
        for statement in statements:
            conn.execute(statement)


def ensure_phase2_schema():
    statements = [
        """CREATE TABLE IF NOT EXISTS retry_attempts (
            id BIGSERIAL PRIMARY KEY, payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
            attempt_number INTEGER NOT NULL, idempotency_key VARCHAR(128) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'SCHEDULED', failure_code VARCHAR(80),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE(payment_id, idempotency_key),
            UNIQUE(payment_id, attempt_number))""",
        "CREATE INDEX IF NOT EXISTS idx_retry_attempts_payment ON retry_attempts(payment_id, created_at DESC)",
        """CREATE TABLE IF NOT EXISTS webhook_endpoints (
            id BIGSERIAL PRIMARY KEY, url TEXT NOT NULL, description VARCHAR(120) NOT NULL DEFAULT '',
            secret VARCHAR(128) NOT NULL, enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS webhook_deliveries (
            id BIGSERIAL PRIMARY KEY, endpoint_id BIGINT NOT NULL REFERENCES webhook_endpoints(id),
            event_type VARCHAR(80) NOT NULL, payload JSONB NOT NULL, status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_http_status INTEGER, last_error TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            delivered_at TIMESTAMPTZ)""",
        "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_due ON webhook_deliveries(status, next_attempt_at)",
    ]
    with db() as conn:
        for statement in statements:
            conn.execute(statement)


def enqueue_webhook_event(conn, event_type, payload):
    endpoints = conn.execute("SELECT id FROM webhook_endpoints WHERE enabled=TRUE").fetchall()
    for endpoint in endpoints:
        conn.execute("INSERT INTO webhook_deliveries(endpoint_id,event_type,payload) VALUES (%s,%s,%s)",
                     (endpoint['id'], event_type, Jsonb(payload)))


def validate_webhook_url(value: str):
    parsed = urlparse(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=422, detail='Webhook URL must be a public HTTPS URL without embedded credentials')
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
            raise HTTPException(status_code=422, detail='Webhook URL must resolve only to public IP addresses')
    except socket.gaierror:
        raise HTTPException(status_code=422, detail='Webhook hostname could not be resolved')
    return value


async def webhook_worker():
    while True:
        try:
            with db() as conn:
                job = conn.execute("""SELECT d.*, e.url, e.secret FROM webhook_deliveries d
                    JOIN webhook_endpoints e ON e.id=d.endpoint_id
                    WHERE d.status IN ('PENDING','RETRY') AND d.next_attempt_at <= NOW() AND e.enabled=TRUE
                    ORDER BY d.created_at LIMIT 1 FOR UPDATE OF d SKIP LOCKED""").fetchone()
                if job:
                    conn.execute("UPDATE webhook_deliveries SET status='PROCESSING' WHERE id=%s", (job['id'],))
            if not job:
                await asyncio.sleep(2)
                continue
            body = json.dumps({'id': job['id'], 'type': job['event_type'], 'data': job['payload']}, separators=(',', ':'))
            signature = hmac.new(job['secret'].encode(), body.encode(), hashlib.sha256).hexdigest()
            status_code, error = None, None
            try:
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
                    response = await client.post(job['url'], content=body, headers={'Content-Type':'application/json','X-PayShield-Signature':f'sha256={signature}'})
                    status_code = response.status_code
                    if not 200 <= status_code < 300:
                        error = f'Endpoint returned HTTP {status_code}'
            except Exception as exc:
                error = str(exc)[:500]
            attempts = job['attempts'] + 1
            if error is None:
                with db() as conn:
                    conn.execute("UPDATE webhook_deliveries SET status='DELIVERED', attempts=%s, last_http_status=%s, last_error=NULL, delivered_at=NOW() WHERE id=%s", (attempts,status_code,job['id']))
            elif attempts >= 5:
                with db() as conn:
                    conn.execute("UPDATE webhook_deliveries SET status='FAILED', attempts=%s, last_http_status=%s, last_error=%s WHERE id=%s", (attempts,status_code,error,job['id']))
            else:
                delay = min(2 ** attempts, 60)
                with db() as conn:
                    conn.execute("UPDATE webhook_deliveries SET status='RETRY', attempts=%s, last_http_status=%s, last_error=%s, next_attempt_at=NOW() + (%s * INTERVAL '1 second') WHERE id=%s", (attempts,status_code,error,delay,job['id']))
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_phase1_schema()
    ensure_phase2_schema()
    ensure_phase3_schema()
    worker = asyncio.create_task(webhook_worker())
    app.state.webhook_worker = worker
    try:
        yield
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


app = FastAPI(title="PayShield Payment Reliability API", version="1.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_credentials=False,
                   allow_methods=["*"], allow_headers=["*"])


class CreatePayment(BaseModel):
    customer_name: str = Field(min_length=1, max_length=120)
    customer_email: EmailStr
    amount_paise: int = Field(gt=0, le=100_000_000)
    method: str = Field(pattern="^(UPI|Card|Net Banking|Wallet)$")


class RefundRequest(BaseModel):
    amount_paise: int | None = Field(default=None, gt=0)


class SimulateRequest(BaseModel):
    outcome: str = Field(pattern="^(SUCCESS|FAILED)$")
    provider_id: str = Field(default="alpha", pattern="^(alpha|beta|gamma|auto)$")
    routing_strategy: str = Field(default="balanced", pattern="^(balanced|reliability|speed|cost)$")
    failure_code: str = Field(default="NETWORK_TIMEOUT", pattern="^(NETWORK_TIMEOUT|BANK_DECLINED|ISSUER_DECLINED|INSUFFICIENT_FUNDS|INVALID_DETAILS|INVALID_ACCOUNT|RATE_LIMIT|PROVIDER_UNAVAILABLE|AUTH_FAILED)$")
    provider_delay_ms: int = Field(default=0, ge=0, le=15000, description="Mock provider response delay; values above the configured HTTP timeout trigger timeout handling")


class TrafficSimulationRequest(BaseModel):
    count: int = Field(default=20, ge=1, le=100)
    amount_paise: int = Field(default=10000, gt=0, le=100000000)
    success_rate: int = Field(default=90, ge=0, le=100)
    routing_strategy: str = Field(default="balanced", pattern="^(balanced|reliability|speed|cost)$")
    method: str = Field(default="UPI", pattern="^(UPI|Card|Net Banking|Wallet)$")
    customer_prefix: str = Field(default="Traffic Test", min_length=1, max_length=60)


class RetryRequest(BaseModel):
    reason: str = Field(default="merchant_requested", max_length=120)


class WebhookCreate(BaseModel):
    url: str = Field(min_length=10, max_length=2000)
    description: str = Field(default="", max_length=120)


def serialize(row):
    data = dict(row)
    for key in ("created_at", "updated_at"):
        if key in data and data[key]:
            data[key] = data[key].isoformat()
    return data




def ensure_phase3_schema():
    """Additive Phase 3 tables; existing payment data is never dropped."""
    statements = [
        """CREATE TABLE IF NOT EXISTS reconciliation_runs (
            id BIGSERIAL PRIMARY KEY,
            filename VARCHAR(255) NOT NULL DEFAULT 'provider-statement.csv',
            total_rows INTEGER NOT NULL DEFAULT 0,
            matched_rows INTEGER NOT NULL DEFAULT 0,
            missing_rows INTEGER NOT NULL DEFAULT 0,
            mismatch_rows INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS reconciliation_items (
            id BIGSERIAL PRIMARY KEY,
            run_id BIGINT NOT NULL REFERENCES reconciliation_runs(id) ON DELETE CASCADE,
            payment_id VARCHAR(40),
            provider_reference VARCHAR(100),
            internal_amount_paise BIGINT,
            provider_amount_paise BIGINT,
            internal_status VARCHAR(20),
            provider_status VARCHAR(20),
            result VARCHAR(30) NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        "CREATE INDEX IF NOT EXISTS idx_recon_items_run ON reconciliation_items(run_id, result)",
        """CREATE TABLE IF NOT EXISTS audit_logs (
            id BIGSERIAL PRIMARY KEY,
            actor VARCHAR(120) NOT NULL DEFAULT 'merchant-admin',
            action VARCHAR(100) NOT NULL,
            entity_type VARCHAR(60) NOT NULL,
            entity_id VARCHAR(120),
            details JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at DESC)",
        """CREATE TABLE IF NOT EXISTS risk_assessments (
            id BIGSERIAL PRIMARY KEY,
            payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
            score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100),
            level VARCHAR(20) NOT NULL,
            reasons JSONB NOT NULL DEFAULT '[]'::jsonb,
            assessed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(payment_id))""",
    ]
    with db() as conn:
        for statement in statements:
            conn.execute(statement)


@app.get("/health")
def health():
    checks = {}
    try:
        with db() as conn:
            conn.execute("SELECT 1")
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = str(exc)
    try:
        Redis.from_url(REDIS_URL, socket_connect_timeout=1).ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = str(exc)
    try:
        checks["cpp_engine"] = "ok" if core("health").get("ok") else "error"
    except HTTPException:
        checks["cpp_engine"] = "error"
    healthy = all(v == "ok" for v in checks.values())
    return {"status": "ok" if healthy else "degraded", "services": checks}


@app.get("/api/analytics/summary")
def analytics_summary():
    with db() as conn:
        row = conn.execute("""SELECT COUNT(*) AS total_transactions,
            COUNT(*) FILTER (WHERE status='SUCCESS') AS successful_payments,
            COUNT(*) FILTER (WHERE status='FAILED') AS failed_payments,
            COUNT(*) FILTER (WHERE status='PENDING') AS pending_payments,
            COUNT(*) FILTER (WHERE status='REFUNDED') AS refunded_payments,
            COALESCE(SUM(amount_paise) FILTER (WHERE status='SUCCESS'),0) AS successful_volume_paise,
            COALESCE(SUM(amount_paise) FILTER (WHERE status='REFUNDED'),0) AS refunded_volume_paise
            FROM payments""").fetchone()
        methods = conn.execute("SELECT method, COUNT(*) AS count FROM payments GROUP BY method ORDER BY count DESC").fetchall()
        daily = conn.execute("""SELECT TO_CHAR(day, 'DD Mon') AS day,
            COALESCE(SUM(amount_paise) FILTER (WHERE status='SUCCESS'),0) AS volume_paise,
            COUNT(*) FILTER (WHERE status='SUCCESS') AS successful,
            COUNT(*) FILTER (WHERE status='FAILED') AS failed
            FROM (SELECT generate_series(CURRENT_DATE - INTERVAL '6 days', CURRENT_DATE, INTERVAL '1 day')::date AS day) days
            LEFT JOIN payments p ON p.created_at::date=days.day GROUP BY day ORDER BY day""").fetchall()
        failure_categories = conn.execute("SELECT category, COUNT(*) AS count FROM failure_reasons GROUP BY category ORDER BY count DESC").fetchall()
    total = row["total_transactions"] or 0
    success_rate = round((row["successful_payments"] / total) * 100, 1) if total else 0
    return {**row, "success_rate": success_rate, "methods": methods, "daily": daily,
            "failure_categories": failure_categories}


@app.get("/api/providers")
def list_providers():
    """Return configured simulated providers and their performance snapshots."""
    results=[]
    for provider_id, config in PROVIDERS.items():
        try:
            with httpx.Client(timeout=1.5,trust_env=False) as client:
                response=client.get(f"{config['url']}/profile"); response.raise_for_status()
                profile=response.json(); profile["available"]=True; results.append(profile)
        except httpx.HTTPError:
            results.append({"provider_id":provider_id,"name":config["name"],"available":False,"mode":"SIMULATED","requests":0,"successes":0,"failures":0,"success_rate_target":None,"base_latency_ms":None,"cost_paise":None,"observed_success_rate":None,"average_latency_ms":None})
    return results


def _provider_snapshots():
    snapshots = []
    for provider_id, config in PROVIDERS.items():
        try:
            with httpx.Client(timeout=1.5, trust_env=False) as client:
                response = client.get(f"{config['url']}/profile")
                response.raise_for_status()
                profile = response.json()
                profile["available"] = True
                snapshots.append(profile)
        except httpx.HTTPError:
            snapshots.append({
                "provider_id": provider_id, "name": config["name"], "available": False,
                "requests": 0, "successes": 0, "failures": 0,
                "success_rate_target": None, "base_latency_ms": None,
                "cost_paise": None, "observed_success_rate": None,
                "average_latency_ms": None
            })
    return snapshots


def _recommend_provider(strategy: str = "balanced"):
    available = [p for p in _provider_snapshots() if p.get("available")]
    if not available:
        raise HTTPException(status_code=503, detail="No simulated payment providers are currently available")

    def reliability(p):
        # Use observed performance after traffic exists; otherwise use configured teaching target.
        return float(p.get("observed_success_rate") if p.get("observed_success_rate") is not None
                     else p.get("success_rate_target") or 0)

    def latency(p):
        return float(p.get("average_latency_ms") if p.get("average_latency_ms") is not None
                     else p.get("base_latency_ms") or 999999)

    def cost(p):
        return float(p.get("cost_paise") or 999999)

    if strategy == "reliability":
        ranked = sorted(available, key=lambda p: (reliability(p), -latency(p)), reverse=True)
        explanation = "Selected the available provider with the highest observed success rate (or configured target before traffic)."
    elif strategy == "speed":
        ranked = sorted(available, key=lambda p: (latency(p), -reliability(p)))
        explanation = "Selected the available provider with the lowest measured latency (or base latency before traffic)."
    elif strategy == "cost":
        ranked = sorted(available, key=lambda p: (cost(p), -reliability(p)))
        explanation = "Selected the available provider with the lowest simulated processing cost."
    else:
        # Normalize each dimension to 0..1. Higher reliability and lower latency/cost are better.
        max_latency = max(latency(p) for p in available) or 1
        max_cost = max(cost(p) for p in available) or 1
        min_latency = min(latency(p) for p in available)
        min_cost = min(cost(p) for p in available)
        min_rel = min(reliability(p) for p in available)
        max_rel = max(reliability(p) for p in available)
        def score(p):
            rel = 1.0 if max_rel == min_rel else (reliability(p) - min_rel) / (max_rel - min_rel)
            speed = 1.0 if max_latency == min_latency else (max_latency - latency(p)) / (max_latency - min_latency)
            cheap = 1.0 if max_cost == min_cost else (max_cost - cost(p)) / (max_cost - min_cost)
            return round(0.50 * rel + 0.30 * speed + 0.20 * cheap, 4)
        ranked = sorted(available, key=lambda p: (score(p), reliability(p)), reverse=True)
        explanation = "Balanced score: 50% reliability, 30% latency and 20% cost. Each dimension is normalized across currently available providers."
    winner = ranked[0]
    return {
        "strategy": strategy,
        "recommended_provider": winner,
        "ranking": [
            {"provider_id": p["provider_id"], "name": p["name"],
             "success_rate": reliability(p), "latency_ms": latency(p),
             "cost_paise": cost(p),
             "score": (round(0.50 * (1.0 if max(reliability(x) for x in available) == min(reliability(x) for x in available) else (reliability(p)-min(reliability(x) for x in available))/(max(reliability(x) for x in available)-min(reliability(x) for x in available))) +
                              0.30 * (1.0 if max(latency(x) for x in available) == min(latency(x) for x in available) else (max(latency(x) for x in available)-latency(p))/(max(latency(x) for x in available)-min(latency(x) for x in available))) +
                              0.20 * (1.0 if max(cost(x) for x in available) == min(cost(x) for x in available) else (max(cost(x) for x in available)-cost(p))/(max(cost(x) for x in available)-min(cost(x) for x in available))), 4)
                      if strategy == "balanced" else None)}
            for p in ranked
        ],
        "explanation": explanation
    }


@app.get("/api/routing/recommendation")
def routing_recommendation(strategy: str = "balanced"):
    if strategy not in ("balanced", "reliability", "speed", "cost"):
        raise HTTPException(status_code=422, detail="strategy must be balanced, reliability, speed or cost")
    return _recommend_provider(strategy)



@app.get("/api/assistant/ask")
def assistant_ask(question: str = Query(..., min_length=2, max_length=300)):
    """Answer supported analytics questions using live PayShield data."""
    q = question.lower().strip()

    # Provider performance and routing questions
    if any(word in q for word in ("provider", "routing", "latency", "fastest", "cheapest")):
        strategy = "balanced"
        if any(word in q for word in ("reliable", "reliability", "highest success")):
            strategy = "reliability"
        elif any(word in q for word in ("fast", "speed", "latency")):
            strategy = "speed"
        elif any(word in q for word in ("cheap", "cost", "lowest price")):
            strategy = "cost"

        try:
            result = _recommend_provider(strategy)
            winner = result["recommended_provider"]
            answer = (
                f"{winner['name']} is recommended using the {strategy} strategy. "
                f"{result['explanation']}"
            )
            return {
                "question": question,
                "answer": answer,
                "data": result,
                "source": "PayShield provider simulators"
            }
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Provider recommendation unavailable: {exc}")

    # Failure analysis questions
    if any(word in q for word in ("failure", "failed", "decline", "error reason")):
        with db() as conn:
            failures = conn.execute("""
                SELECT failure_code, category, COUNT(*) AS count
                FROM failure_reasons
                GROUP BY failure_code, category
                ORDER BY count DESC
                LIMIT 5
            """).fetchall()

        if not failures:
            answer = "No recorded payment failure reasons were found."
        else:
            top = failures[0]
            answer = (
                f"The most frequently recorded failure is {top['failure_code']} "
                f"({top['category']}), with {top['count']} recorded occurrence(s)."
            )

        return {
            "question": question,
            "answer": answer,
            "data": failures,
            "source": "PayShield failure_reasons table"
        }

    # Today's payment statistics
    if "today" in q:
        with db() as conn:
            row = conn.execute("""
                SELECT COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE status='SUCCESS') AS successful,
                    COUNT(*) FILTER (WHERE status='FAILED') AS failed,
                    COUNT(*) FILTER (WHERE status='PENDING') AS pending,
                    COUNT(*) FILTER (WHERE status='REFUNDED') AS refunded,
                    COALESCE(SUM(amount_paise) FILTER (WHERE status='SUCCESS'), 0)
                        AS successful_volume_paise
                FROM payments
                WHERE created_at::date = CURRENT_DATE
            """).fetchone()

        answer = (
            f"Today: {row['total']} payments, {row['successful']} successful, "
            f"{row['failed']} failed, {row['pending']} pending and "
            f"{row['refunded']} refunded. Successful volume: "
            f"Rs. {row['successful_volume_paise'] / 100:.2f}."
        )
        return {
            "question": question,
            "answer": answer,
            "data": row,
            "source": "PayShield PostgreSQL payments table"
        }

    # Successful payment volume questions
    if any(word in q for word in ("volume", "total amount", "successful amount", "sales", "revenue")):
        with db() as conn:
            row = conn.execute("""
                SELECT
                    COALESCE(SUM(amount_paise) FILTER (WHERE status='SUCCESS'), 0)
                        AS successful_volume_paise,
                    COUNT(*) FILTER (WHERE status='SUCCESS') AS successful_payments,
                    COALESCE(SUM(amount_paise) FILTER (WHERE status='REFUNDED'), 0)
                        AS refunded_volume_paise
                FROM payments
            """).fetchone()

        answer = (
            f"Successful payment volume is Rs. "
            f"{row['successful_volume_paise'] / 100:.2f} across "
            f"{row['successful_payments']} successful payments. "
            f"Recorded refunded volume is Rs. "
            f"{row['refunded_volume_paise'] / 100:.2f}."
        )
        return {
            "question": question,
            "answer": answer,
            "data": row,
            "source": "PayShield PostgreSQL payments table"
        }

    # General payment summary
    with db() as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status='SUCCESS') AS successful,
                COUNT(*) FILTER (WHERE status='FAILED') AS failed,
                COUNT(*) FILTER (WHERE status='PENDING') AS pending,
                COUNT(*) FILTER (WHERE status='REFUNDED') AS refunded,
                COALESCE(SUM(amount_paise) FILTER (WHERE status='SUCCESS'), 0)
                    AS successful_volume_paise
            FROM payments
        """).fetchone()

    total = row["total"] or 0
    success_rate = round((row["successful"] / total) * 100, 1) if total else 0

    answer = (
        f"PayShield has {total} total payments: {row['successful']} successful, "
        f"{row['failed']} failed, {row['pending']} pending and "
        f"{row['refunded']} refunded. Success rate: {success_rate}%. "
        f"Successful payment volume: Rs. "
        f"{row['successful_volume_paise'] / 100:.2f}."
    )

    return {
        "question": question,
        "answer": answer,
        "data": {**row, "success_rate": success_rate},
        "source": "PayShield PostgreSQL payments table"
    }

@app.post("/api/traffic-simulator/run")
def run_traffic_simulation(payload: TrafficSimulationRequest):
    """Generate sandbox payments and process them through the selected smart-routing strategy."""
    provider_profiles = [p for p in _provider_snapshots() if p.get("available")]
    if not provider_profiles:
        raise HTTPException(status_code=503, detail="No simulated providers are currently available")
    results = []
    for index in range(payload.count):
        outcome = "SUCCESS" if random.randint(1, 100) <= payload.success_rate else "FAILED"
        failure_code = "NETWORK_TIMEOUT" if outcome == "FAILED" else "NETWORK_TIMEOUT"
        create_payload = CreatePayment(
            customer_name=f"{payload.customer_prefix} {index + 1}",
            customer_email=f"traffic-{uuid.uuid4().hex[:12]}@payshield.test",
            amount_paise=payload.amount_paise,
            method=payload.method
        )
        created = create_payment(create_payload, "traffic-" + uuid.uuid4().hex)
        payment_id = created["payment_id"]
        try:
            simulated = simulate_payment(
                payment_id,
                SimulateRequest(outcome=outcome, provider_id="auto",
                                routing_strategy=payload.routing_strategy,
                                failure_code=failure_code, provider_delay_ms=0)
            )
            results.append({
                "payment_id": payment_id,
                "status": simulated.get("status", outcome),
                "provider": simulated.get("provider"),
                "provider_id": simulated.get("provider_id"),
                "amount_paise": payload.amount_paise
            })
        except HTTPException as exc:
            results.append({"payment_id": payment_id, "status": "ERROR",
                            "provider": None, "provider_id": None,
                            "amount_paise": payload.amount_paise, "error": str(exc.detail)})
    successful = sum(1 for item in results if item["status"] == "SUCCESS")
    failed = sum(1 for item in results if item["status"] == "FAILED")
    with db() as conn:
        row = conn.execute("""INSERT INTO traffic_simulation_runs
            (requested_count, completed_count, successful_count, failed_count,
             amount_paise, success_rate_target, routing_strategy, results)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, created_at""",
            (payload.count, len(results), successful, failed, payload.amount_paise,
             payload.success_rate, payload.routing_strategy, Jsonb(results))).fetchone()
        record_audit(conn, "TRAFFIC_SIMULATION_COMPLETED", "traffic_simulation", row["id"],
                     {"requested": payload.count, "completed": len(results),
                      "successful": successful, "failed": failed,
                      "routing_strategy": payload.routing_strategy})
    return {
        "run_id": row["id"], "created_at": row["created_at"],
        "requested": payload.count, "completed": len(results),
        "successful": successful, "failed": failed,
        "errors": len(results) - successful - failed,
        "target_success_rate": payload.success_rate,
        "observed_success_rate": round(successful * 100 / len(results), 1) if results else 0,
        "routing_strategy": payload.routing_strategy,
        "results": results
    }


@app.get("/api/traffic-simulator/runs")
def list_traffic_simulation_runs(limit: int = Query(default=10, ge=1, le=50)):
    with db() as conn:
        return conn.execute("""SELECT id, requested_count, completed_count, successful_count,
            failed_count, amount_paise, success_rate_target, routing_strategy, created_at
            FROM traffic_simulation_runs ORDER BY created_at DESC LIMIT %s""", (limit,)).fetchall()


@app.get("/api/payments")
def list_payments(status: str | None = None, method: str | None = None,
                  search: str | None = None, limit: int = Query(default=200, ge=1, le=1000)):
    clauses, params = [], []
    if status and status in ("PENDING", "SUCCESS", "FAILED", "REFUNDED"):
        clauses.append("status=%s"); params.append(status)
    if method and method in ("UPI", "Card", "Net Banking", "Wallet"):
        clauses.append("method=%s"); params.append(method)
    if search:
        clauses.append("(payment_id ILIKE %s OR customer_name ILIKE %s OR customer_email ILIKE %s)")
        params.extend([f"%{search}%"] * 3)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with db() as conn:
        rows = conn.execute(f"SELECT * FROM payments{where} ORDER BY created_at DESC LIMIT %s", (*params, limit)).fetchall()
    return [serialize(r) for r in rows]


@app.get("/api/payments/export.csv")
def export_payments_csv():
    with db() as conn:
        rows = conn.execute("SELECT payment_id,customer_name,customer_email,amount_paise,currency,method,status,created_at FROM payments ORDER BY created_at DESC").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["payment_id", "customer_name", "customer_email", "amount_paise", "currency", "method", "status", "created_at"])
    for row in rows:
        writer.writerow([row[k].isoformat() if k == "created_at" else row[k] for k in row.keys()])
    return Response(output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=payshield-transactions.csv"})


@app.post("/api/payments")
def create_payment(payload: CreatePayment, idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128)):
    validated = core("validate", payload.amount_paise)
    if not validated["valid"]:
        raise HTTPException(status_code=422, detail=validated["message"])
    fingerprint = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    with db() as conn:
        existing = conn.execute("SELECT * FROM payments WHERE idempotency_key=%s", (idempotency_key,)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise HTTPException(status_code=409, detail="Idempotency key was already used with different request details")
            return {**serialize(existing), "replayed": True}
        payment_id = "PAY-" + uuid.uuid4().hex[:16].upper()
        row = conn.execute("""INSERT INTO payments(payment_id,idempotency_key,request_fingerprint,customer_name,customer_email,amount_paise,method,status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,'PENDING') ON CONFLICT (idempotency_key) DO NOTHING RETURNING *""",
            (payment_id,idempotency_key,fingerprint,payload.customer_name,payload.customer_email,payload.amount_paise,payload.method)).fetchone()
        if row is None:
            existing = conn.execute("SELECT * FROM payments WHERE idempotency_key=%s", (idempotency_key,)).fetchone()
            if not existing or existing["request_fingerprint"] != fingerprint:
                raise HTTPException(status_code=409, detail="Idempotency key conflict")
            return {**serialize(existing), "replayed": True}
        conn.execute("INSERT INTO payment_events(payment_id,event_type,new_status,event_data) VALUES (%s,'PAYMENT_CREATED','PENDING',%s)",
                     (payment_id, Jsonb({"method": payload.method})))
        record_audit(conn, "PAYMENT_CREATED", "payment", payment_id, {"amount_paise": payload.amount_paise, "method": payload.method})
        enqueue_webhook_event(conn, 'payment.created', {"payment_id": payment_id, "status": "PENDING", "amount_paise": payload.amount_paise})
    try:
        Redis.from_url(REDIS_URL).setex(f"payment:{payment_id}", 300, json.dumps(serialize(row)))
    except Exception:
        pass
    return {**serialize(row), "replayed": False}


@app.get("/api/payments/{payment_id}")
def get_payment(payment_id: str):
    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id=%s", (payment_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment not found")
        events = conn.execute("SELECT * FROM payment_events WHERE payment_id=%s ORDER BY created_at DESC", (payment_id,)).fetchall()
        failure = conn.execute("SELECT * FROM failure_reasons WHERE payment_id=%s ORDER BY created_at DESC LIMIT 1", (payment_id,)).fetchone()
    result = serialize(row)
    result["events"] = [serialize(e) for e in events]
    result["failure_reason"] = serialize(failure) if failure else None
    return result


@app.post("/api/payments/{payment_id}/simulate")
def simulate_payment(payment_id: str, payload: SimulateRequest | None = None, outcome: str | None = None):
    # Accept the original ?outcome=SUCCESS contract and the JSON body.
    if payload is None:
        if outcome not in ("SUCCESS", "FAILED"):
            raise HTTPException(status_code=422, detail="outcome must be SUCCESS or FAILED")
        payload = SimulateRequest(outcome=outcome)

    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id=%s FOR UPDATE", (payment_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment not found")
        if row["status"] != "PENDING":
            raise HTTPException(status_code=409, detail="Only pending payments can be sent to the provider simulator")

    provider_timed_out = False
    resolved_by_status_check = False
    provider_reference = None
    resolved_provider_id = payload.provider_id
    routing_decision = None
    if payload.provider_id == "auto":
        routing_decision = _recommend_provider(payload.routing_strategy)
        resolved_provider_id = routing_decision["recommended_provider"]["provider_id"]
    selected_provider = PROVIDERS[resolved_provider_id]
    selected_provider_url = selected_provider["url"]
    final_outcome = payload.outcome
    provider_payload = {"payment_id": payment_id, "outcome": payload.outcome, "delay_ms": payload.provider_delay_ms, "failure_code": payload.failure_code}
    try:
        with httpx.Client(timeout=PROVIDER_TIMEOUT_SECONDS, trust_env=False) as client:
            response = client.post(f"{selected_provider_url}/charges", json=provider_payload)
            response.raise_for_status()
            provider_result = response.json()
    except httpx.TimeoutException:
        provider_timed_out = True
        # A timeout means the response was late, not necessarily that the provider
        # did not process the payment. Query by the same payment ID before deciding.
        try:
            with httpx.Client(timeout=1.0, trust_env=False) as client:
                status_response = client.get(f"{selected_provider_url}/charges/{payment_id}")
                status_response.raise_for_status()
                provider_result = status_response.json()
                resolved_by_status_check = True
                final_outcome = provider_result["status"]
        except (httpx.HTTPError, KeyError, ValueError):
            provider_result = None
            final_outcome = "FAILED"
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Mock payment provider is unavailable: {exc}") from exc

    if provider_result:
        provider_reference = provider_result.get("provider_reference")
        final_outcome = provider_result.get("status", final_outcome)

    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id=%s FOR UPDATE", (payment_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment not found")
        transition = core("transition", row["status"], final_outcome)
        if not transition["allowed"]:
            raise HTTPException(status_code=409, detail=transition["message"])
        updated = conn.execute("UPDATE payments SET status=%s, updated_at=NOW() WHERE payment_id=%s RETURNING *",
                               (final_outcome, payment_id)).fetchone()
        event_data = {"provider": selected_provider["name"], "provider_id": resolved_provider_id, "routing_strategy": payload.routing_strategy if payload.provider_id == "auto" else None, "routing_decision": routing_decision, "provider_reference": provider_reference,
                      "provider_delay_ms": payload.provider_delay_ms, "provider_http_timeout": provider_timed_out,
                      "resolved_by_status_check": resolved_by_status_check,
                      "failure_code": payload.failure_code if final_outcome == "FAILED" else None}
        event_type = "PROVIDER_TIMEOUT_STATUS_RESOLVED" if provider_timed_out and resolved_by_status_check else "PAYMENT_STATUS_CHANGED"
        conn.execute("INSERT INTO payment_events(payment_id,event_type,previous_status,new_status,event_data) VALUES (%s,%s,%s,%s,%s)",
                     (payment_id, event_type, row["status"], final_outcome, Jsonb(event_data)))
        record_audit(conn, "PAYMENT_STATUS_CHANGED", "payment", payment_id, {"from": row["status"], "to": final_outcome, "failure_code": payload.failure_code if final_outcome == "FAILED" else None, "provider_timeout": provider_timed_out, "provider": selected_provider["name"], "provider_id": payload.provider_id})
        enqueue_webhook_event(conn, 'payment.' + final_outcome.lower(), {"payment_id": payment_id,
            "previous_status": row["status"], "status": final_outcome, "provider_reference": provider_reference,
            "provider_http_timeout": provider_timed_out, "resolved_by_status_check": resolved_by_status_check})
        conn.execute("UPDATE retry_attempts SET status=%s WHERE payment_id=%s AND status='SCHEDULED'", (final_outcome, payment_id))
        if final_outcome == "FAILED":
            if provider_timed_out and not resolved_by_status_check:
                code = "PROVIDER_STATUS_UNKNOWN"
                category = "PROVIDER_UNCERTAIN"
                description = "The provider request timed out and its final outcome could not be confirmed. Check provider status before any retry."
                retryable = False
            else:
                details = {
                    "NETWORK_TIMEOUT": ("NETWORK", "The provider response exceeded the configured request timeout.", True),
                    "BANK_DECLINED": ("BANK_DECLINED", "The issuing bank declined the payment.", False),
                    "ISSUER_DECLINED": ("ISSUER_DECLINED", "The card or payment issuer declined this transaction.", False),
                    "INSUFFICIENT_FUNDS": ("INSUFFICIENT_FUNDS", "The account does not have enough available funds.", False),
                    "INVALID_DETAILS": ("INVALID_DETAILS", "The supplied payment details were invalid.", False),
                    "INVALID_ACCOUNT": ("INVALID_ACCOUNT", "The account identifier or account details are invalid.", False),
                    "RATE_LIMIT": ("RATE_LIMIT", "The provider rejected the request because its rate limit was exceeded.", True),
                    "PROVIDER_UNAVAILABLE": ("PROVIDER_UNAVAILABLE", "The provider is temporarily unavailable.", True),
                    "AUTH_FAILED": ("AUTH_FAILED", "Provider authentication failed; credentials or configuration must be corrected.", False),
                }
                category, description, retryable = details[payload.failure_code]
                code = payload.failure_code
            conn.execute("INSERT INTO failure_reasons(payment_id,failure_code,category,description,retryable) VALUES (%s,%s,%s,%s,%s)",
                         (payment_id, code, category, description, retryable))
    return {**serialize(updated), "provider": selected_provider["name"], "provider_id": resolved_provider_id, "routing_strategy": payload.routing_strategy if payload.provider_id == "auto" else None, "routing_decision": routing_decision, "provider_reference": provider_reference,
            "provider_http_timeout": provider_timed_out, "resolved_by_status_check": resolved_by_status_check,
            "provider_delay_ms": payload.provider_delay_ms}


@app.post("/api/payments/{payment_id}/refunds")
def refund_payment(payment_id: str, payload: RefundRequest):
    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id=%s FOR UPDATE", (payment_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment not found")
        if row["status"] != "SUCCESS":
            raise HTTPException(status_code=409, detail="Only successful payments can be refunded")
        amount = payload.amount_paise or row["amount_paise"]
        if amount != row["amount_paise"]:
            raise HTTPException(status_code=422, detail="This demo supports full refunds only")
        refund_id = "REF-" + uuid.uuid4().hex[:16].upper()
        conn.execute("INSERT INTO refunds(refund_id,payment_id,amount_paise) VALUES (%s,%s,%s)", (refund_id,payment_id,amount))
        updated = conn.execute("UPDATE payments SET status='REFUNDED', updated_at=NOW() WHERE payment_id=%s RETURNING *", (payment_id,)).fetchone()
        conn.execute("INSERT INTO payment_events(payment_id,event_type,previous_status,new_status,event_data) VALUES (%s,'PAYMENT_REFUNDED','SUCCESS','REFUNDED',%s)",
                     (payment_id, Jsonb({"refund_id": refund_id, "amount_paise": amount})))
        record_audit(conn, "PAYMENT_REFUNDED", "refund", refund_id, {"payment_id": payment_id, "amount_paise": amount})
        enqueue_webhook_event(conn, 'payment.refunded', {"payment_id": payment_id, "refund_id": refund_id, "amount_paise": amount})
    return {"refund_id": refund_id, "payment": serialize(updated)}


@app.post("/api/payments/{payment_id}/retry")
def retry_payment(payment_id: str, payload: RetryRequest, idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128)):
    with db() as conn:
        row = conn.execute("SELECT * FROM payments WHERE payment_id=%s FOR UPDATE", (payment_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment not found")
        prior = conn.execute("SELECT * FROM retry_attempts WHERE payment_id=%s AND idempotency_key=%s", (payment_id,idempotency_key)).fetchone()
        if prior:
            return {"payment_id": payment_id, "attempt_number": prior['attempt_number'], "status": prior['status'], "replayed": True}
        if row['status'] != 'FAILED':
            raise HTTPException(status_code=409, detail="Only failed payments can be retried")
        failure = conn.execute("SELECT * FROM failure_reasons WHERE payment_id=%s ORDER BY created_at DESC LIMIT 1", (payment_id,)).fetchone()
        if not failure or not failure['retryable']:
            raise HTTPException(status_code=409, detail="This failure reason is not eligible for automatic retry")
        count = conn.execute("SELECT COUNT(*) AS n FROM retry_attempts WHERE payment_id=%s", (payment_id,)).fetchone()['n']
        if count >= 3:
            raise HTTPException(status_code=429, detail="Maximum of 3 retry attempts reached")
        attempt = count + 1
        transition = core("retry", row['status'], 'PENDING')
        if not transition.get('allowed'):
            raise HTTPException(status_code=409, detail=transition.get('message','Retry transition rejected'))
        conn.execute("INSERT INTO retry_attempts(payment_id,attempt_number,idempotency_key,status,failure_code) VALUES (%s,%s,%s,'SCHEDULED',%s)", (payment_id,attempt,idempotency_key,failure['failure_code']))
        updated = conn.execute("UPDATE payments SET status='PENDING', updated_at=NOW() WHERE payment_id=%s RETURNING *", (payment_id,)).fetchone()
        conn.execute("INSERT INTO payment_events(payment_id,event_type,previous_status,new_status,event_data) VALUES (%s,'PAYMENT_RETRY_SCHEDULED','FAILED','PENDING',%s)", (payment_id,Jsonb({"attempt_number":attempt,"reason":payload.reason})))
        record_audit(conn, "PAYMENT_RETRY_SCHEDULED", "payment", payment_id, {"attempt_number": attempt, "failure_code": failure["failure_code"]})
        enqueue_webhook_event(conn, 'payment.retry_scheduled', {"payment_id":payment_id,"attempt_number":attempt})
    return {"payment":serialize(updated),"attempt_number":attempt,"status":"SCHEDULED","replayed":False,"message":"Retry scheduled. In this sandbox, simulate the next payment result from the transaction screen."}


@app.get("/api/payments/{payment_id}/retries")
def get_payment_retries(payment_id: str):
    with db() as conn:
        if not conn.execute("SELECT 1 FROM payments WHERE payment_id=%s", (payment_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Payment not found")
        rows = conn.execute("SELECT * FROM retry_attempts WHERE payment_id=%s ORDER BY attempt_number", (payment_id,)).fetchall()
    return [serialize(row) for row in rows]


@app.post("/api/webhooks")
def create_webhook(payload: WebhookCreate):
    url = validate_webhook_url(payload.url)
    secret = 'whsec_' + uuid.uuid4().hex + uuid.uuid4().hex[:8]
    with db() as conn:
        row = conn.execute("INSERT INTO webhook_endpoints(url,description,secret) VALUES (%s,%s,%s) RETURNING id,url,description,enabled,created_at", (url,payload.description,secret)).fetchone()
        record_audit(conn, "WEBHOOK_REGISTERED", "webhook_endpoint", row["id"], {"url": url, "description": payload.description})
    return {**serialize(row), "signing_secret": secret, "warning": "Copy the signing secret now; it is shown only once."}


@app.get("/api/webhooks")
def list_webhooks():
    with db() as conn:
        rows = conn.execute("SELECT id,url,description,enabled,created_at FROM webhook_endpoints ORDER BY created_at DESC").fetchall()
    return [serialize(row) for row in rows]


@app.patch("/api/webhooks/{endpoint_id}")
def update_webhook(endpoint_id: int, enabled: bool = Query(...)):
    with db() as conn:
        row = conn.execute("UPDATE webhook_endpoints SET enabled=%s WHERE id=%s RETURNING id,url,description,enabled,created_at", (enabled,endpoint_id)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    return serialize(row)


@app.get("/api/webhooks/deliveries")
def list_webhook_deliveries(limit: int = Query(default=100, ge=1, le=500)):
    with db() as conn:
        rows = conn.execute("""SELECT d.id,d.endpoint_id,e.url,d.event_type,d.status,d.attempts,d.last_http_status,d.last_error,d.created_at,d.delivered_at,d.next_attempt_at
            FROM webhook_deliveries d JOIN webhook_endpoints e ON e.id=d.endpoint_id ORDER BY d.created_at DESC LIMIT %s""", (limit,)).fetchall()
    return [serialize(row) for row in rows]


@app.post("/api/webhooks/deliveries/{delivery_id}/retry")
def retry_webhook_delivery(delivery_id: int):
    with db() as conn:
        row = conn.execute("UPDATE webhook_deliveries SET status='RETRY', attempts=0, next_attempt_at=NOW(), last_error=NULL WHERE id=%s AND status IN ('FAILED','RETRY') RETURNING id", (delivery_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=409, detail="Delivery not found or is not eligible for manual retry")
    return {"delivery_id":delivery_id,"status":"RETRY"}


@app.get("/api/audit-logs")
def list_audit_logs(limit: int = Query(default=100, ge=1, le=500)):
    """Return recent operational audit events, newest first."""
    with db() as conn:
        return conn.execute(
            """SELECT id, actor, action, entity_type, entity_id, details, created_at
               FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT %s""",
            (limit,)
        ).fetchall()


@app.post("/api/reconciliation/import")
async def import_provider_statement(request: Request, filename: str = Query(default="provider-statement.csv", max_length=255)):
    """Import a CSV with payment_id, amount_paise, status and optional provider_reference."""
    raw = (await request.body()).decode("utf-8-sig")
    if not raw.strip():
        raise HTTPException(status_code=400, detail="CSV file is empty")
    try:
        reader = csv.DictReader(io.StringIO(raw))
        required = {"payment_id", "amount_paise", "status"}
        if not reader.fieldnames or not required.issubset({x.strip() for x in reader.fieldnames}):
            raise ValueError("CSV headers must include payment_id,amount_paise,status")
        rows = list(reader)
        if len(rows) > 10000:
            raise ValueError("Maximum 10,000 statement rows per import")
        normalized = []
        for line, row in enumerate(rows, start=2):
            pid = (row.get("payment_id") or "").strip()
            status_value = (row.get("status") or "").strip().upper()
            amount = int((row.get("amount_paise") or "").strip())
            if not pid or amount <= 0 or status_value not in {"SUCCESS","FAILED","PENDING","REFUNDED"}:
                raise ValueError(f"Invalid payment_id, amount_paise or status on CSV line {line}")
            normalized.append((pid, amount, status_value, (row.get("provider_reference") or "").strip()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    matched = missing = mismatch = 0
    with db() as conn:
        cur = conn.execute("INSERT INTO reconciliation_runs(filename,total_rows) VALUES (%s,%s) RETURNING id",
                           (filename, len(normalized)))
        run_id = cur.fetchone()["id"]
        for pid, provider_amount, provider_status, reference in normalized:
            payment = conn.execute("SELECT payment_id,amount_paise,status FROM payments WHERE payment_id=%s", (pid,)).fetchone()
            if not payment:
                result, details = "MISSING_INTERNAL", "Provider statement contains a payment not found in PayShield."
                missing += 1
                internal_amount, internal_status = None, None
            elif int(payment["amount_paise"]) != provider_amount or payment["status"] != provider_status:
                result = "MISMATCH"
                differences = []
                if int(payment["amount_paise"]) != provider_amount: differences.append("amount differs")
                if payment["status"] != provider_status: differences.append("status differs")
                details = " and ".join(differences).capitalize() + "."
                mismatch += 1
                internal_amount, internal_status = payment["amount_paise"], payment["status"]
            else:
                result, details = "MATCHED", "Amount and status match."
                matched += 1
                internal_amount, internal_status = payment["amount_paise"], payment["status"]
            conn.execute("""INSERT INTO reconciliation_items
                (run_id,payment_id,provider_reference,internal_amount_paise,provider_amount_paise,
                 internal_status,provider_status,result,details)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (run_id,pid or None,reference or None,internal_amount,provider_amount,internal_status,provider_status,result,details))
        conn.execute("""UPDATE reconciliation_runs SET matched_rows=%s,missing_rows=%s,mismatch_rows=%s WHERE id=%s""",
                     (matched,missing,mismatch,run_id))
        record_audit(conn, "RECONCILIATION_IMPORTED", "reconciliation_run", run_id,
                     {"filename": filename, "total_rows": len(normalized), "matched": matched, "missing": missing, "mismatched": mismatch})
    return {"run_id":run_id,"total_rows":len(normalized),"matched":matched,"missing":missing,"mismatched":mismatch}


@app.get("/api/reconciliation/runs")
def reconciliation_runs():
    with db() as conn:
        return conn.execute("SELECT * FROM reconciliation_runs ORDER BY created_at DESC LIMIT 50").fetchall()


@app.get("/api/reconciliation/runs/{run_id}")
def reconciliation_run_detail(run_id: int):
    with db() as conn:
        run = conn.execute("SELECT * FROM reconciliation_runs WHERE id=%s",(run_id,)).fetchone()
        if not run: raise HTTPException(status_code=404,detail="Reconciliation run not found")
        items = conn.execute("SELECT * FROM reconciliation_items WHERE run_id=%s ORDER BY id",(run_id,)).fetchall()
        return {"run":run,"items":items}


def calculate_risk(payment, failed_attempts, recent_count):
    score, reasons = 0, []
    amount = int(payment["amount_paise"])
    if amount >= 10000000:
        score += 35; reasons.append("High transaction amount (â‚¹100,000 or more)")
    elif amount >= 5000000:
        score += 20; reasons.append("Elevated transaction amount (â‚¹50,000 or more)")
    if failed_attempts >= 3:
        score += 30; reasons.append("Three or more failed payment attempts")
    elif failed_attempts >= 1:
        score += 10; reasons.append("At least one failed payment attempt")
    if recent_count >= 5:
        score += 25; reasons.append("Five or more payments created by this customer in the last hour")
    elif recent_count >= 3:
        score += 12; reasons.append("Multiple payments created by this customer in the last hour")
    score = min(score,100)
    level = "HIGH" if score >= 60 else "MEDIUM" if score >= 30 else "LOW"
    return score,level,reasons


@app.post("/api/risk/assess")
def assess_risk():
    with db() as conn:
        payments = conn.execute("SELECT * FROM payments ORDER BY created_at DESC LIMIT 500").fetchall()
        for payment in payments:
            failures = conn.execute("SELECT COUNT(*) AS n FROM payment_events WHERE payment_id=%s AND new_status='FAILED'",
                                    (payment["payment_id"],)).fetchone()["n"]
            recent = conn.execute("""SELECT COUNT(*) AS n FROM payments WHERE customer_email=%s
                AND created_at >= NOW() - INTERVAL '1 hour'""",(payment["customer_email"],)).fetchone()["n"]
            score,level,reasons=calculate_risk(payment,failures,recent)
            conn.execute("""INSERT INTO risk_assessments(payment_id,score,level,reasons,assessed_at)
                VALUES (%s,%s,%s,%s,NOW()) ON CONFLICT(payment_id) DO UPDATE SET
                score=EXCLUDED.score,level=EXCLUDED.level,reasons=EXCLUDED.reasons,assessed_at=NOW()""",
                (payment["payment_id"],score,level,Jsonb(reasons)))
        record_audit(conn, "RISK_ASSESSMENT_COMPLETED", "risk_assessment", None, {"payments_assessed": len(payments)})
        rows=conn.execute("""SELECT r.*,p.amount_paise,p.customer_name,p.customer_email,p.status
            FROM risk_assessments r JOIN payments p USING(payment_id)
            ORDER BY r.score DESC,r.assessed_at DESC""").fetchall()
        return rows


@app.get("/api/risk/assessments")
def list_risk_assessments():
    with db() as conn:
        return conn.execute("""SELECT r.*,p.amount_paise,p.customer_name,p.customer_email,p.status
            FROM risk_assessments r JOIN payments p USING(payment_id)
            ORDER BY r.score DESC,r.assessed_at DESC""").fetchall()



