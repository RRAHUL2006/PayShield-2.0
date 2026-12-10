import pytest

from app.services import traffic_sim
from app.db import session_scope
from app.models import Payment, PaymentAttempt
from sqlalchemy import func, select


def test_percentile_nearest_rank():
    v = list(range(1, 101))
    assert traffic_sim.percentile(v, 50) == 50 and traffic_sim.percentile(v, 95) == 95 and traffic_sim.percentile(v, 99) == 99
    assert traffic_sim.percentile([], 95) is None and traffic_sim.percentile([7], 99) == 7


@pytest.mark.parametrize("cfg", [{"count": 0}, {"count": 10**7}, {"concurrency": 0}, {"amount_paise": -1},
                                 {"scenario_mix": {"EVIL": 1}}, {"scenario_mix": {"NONE": 0}}, {"routing_strategy": "x"}])
def test_invalid_config_rejected(cfg):
    with pytest.raises(traffic_sim.SimulationRejected):
        traffic_sim.validate_config(cfg)


def test_run_reaches_terminal_states_and_never_double_charges(sims):
    out = traffic_sim.run_simulation({"count": 60, "concurrency": 6, "seed": 7, "scenario_mix": {
        "NONE": 50, "TRANSIENT_UNAVAILABLE": 10, "TIMEOUT_AFTER_SUCCESS": 15, "TIMEOUT_NOT_PROCESSED": 10, "DECLINE_BANK": 15}})
    rep = out["report"]
    assert rep["total"] == 60 and rep["errors"] == 0 and rep["unresolved"] == 0
    assert rep["succeeded"] + rep["failed"] == 60
    assert rep["by_scenario"]["TIMEOUT_AFTER_SUCCESS"]["succeeded"] == rep["by_scenario"]["TIMEOUT_AFTER_SUCCESS"]["total"]
    assert rep["by_scenario"]["DECLINE_BANK"]["failed"] == rep["by_scenario"]["DECLINE_BANK"]["total"]
    lat = rep["latency_ms"]
    assert lat["p50"] <= lat["p95"] <= lat["p99"] <= lat["max"]
    # provider-side proof: no idempotency key was ever executed twice
    for sim in sims.values():
        keys = [k for k in sim._by_key]
        assert len(keys) == len(set(keys))
    with session_scope() as s:
        multi = s.execute(select(PaymentAttempt.idempotency_key, func.count()).group_by(PaymentAttempt.idempotency_key).having(func.count() > 1)).all()
        assert multi == []
        charged = {}
        for sim in sims.values():
            for rec in sim._by_key.values():
                if rec["status"] == "SUCCESS":
                    charged[rec["payment_id"]] = charged.get(rec["payment_id"], 0) + 1
        assert all(n == 1 for n in charged.values()), "a payment was charged more than once"


def test_reports_are_downloadable_and_csv_is_safe(sims):
    out = traffic_sim.run_simulation({"count": 5, "concurrency": 2, "seed": 1})
    from app.db import session_scope
    from app.models import TrafficSimulationRun
    with session_scope() as s:
        csv_text = traffic_sim.to_csv(s.get(TrafficSimulationRun, out["run_id"]).results)
    assert csv_text.splitlines()[0].startswith("index,payment_id") and len(csv_text.splitlines()) == 6
    assert traffic_sim.to_csv([{"index": 0, "error": "=cmd()", "latency_ms": 1}]).count("'=cmd()") == 1


from tests.test_api import client, login  # noqa: E402,F401


def test_simulator_api(client):
    h = login(client, "op@x.io")
    c = client
    r = c.post("/api/v1/simulator/run", json={"count": 8, "concurrency": 2, "seed": 3}, headers=h)
    assert r.status_code == 200, r.text
    rid = r.json()["run_id"]
    assert c.get("/api/v1/simulator/runs", headers=h).json()[0]["id"] == rid
    assert c.get(f"/api/v1/simulator/runs/{rid}/report.csv", headers=h).headers["content-type"].startswith("text/csv")
    assert c.get(f"/api/v1/simulator/runs/{rid}/report.json", headers=h).json()["report"]["total"] == 8
    assert c.post("/api/v1/simulator/run", json={"count": 0}, headers=h).status_code == 422
    assert c.get("/api/v1/simulator/runs/999999", headers=h).status_code == 404
    assert c.post("/api/v1/simulator/run", json={"count": 2}).status_code in (401, 403)
    assert c.post("/api/v1/simulator/run", json={"count": 2}, headers=login(c, "viewer@x.io")).status_code == 403


def test_v1_traffic_simulator_contract_still_works_under_legacy_prefix(client):
    h = login(client, "op@x.io")
    r = client.post("/api/traffic-simulator/run", json={"count": 6, "success_rate": 100, "routing_strategy": "speed", "method": "Card"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert {"run_id", "requested", "completed", "successful", "failed", "errors", "target_success_rate", "observed_success_rate", "routing_strategy", "results"} <= set(body)
    assert body["requested"] == 6 and body["completed"] == 6 and body["successful"] == 6 and body["target_success_rate"] == 100
    runs = client.get("/api/traffic-simulator/runs", headers=h).json()
    assert runs[0]["id"] == body["run_id"] and runs[0]["requested_count"] == 6
    assert client.post("/api/traffic-simulator/run", json={"count": 101}, headers=h).status_code == 422
