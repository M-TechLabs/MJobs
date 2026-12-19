"""MJ-REF-027 desktop watchdog: fake prober/runner only; no Docker, network or process action."""
from __future__ import annotations

import json
import subprocess

import pytest

from tools.maintenance import desktop_watchdog as dw

BASE = "http://127.0.0.1:18700"
READY = dw.Probe(200, {"status": "ready", "checks": {}})
HEALTH = dw.Probe(200, {"status": "ok"})
ALL_WORKERS = {q: True for q in dw.QUEUE_SERVICE}


def degraded(**overrides):
    checks = {"configuration": True, "database": True, "queue": True, "worker": True,
              "scheduler": True, "schema": True, "workers": dict(ALL_WORKERS)}
    checks.update(overrides)
    return dw.Probe(503, {"status": "degraded", "checks": checks})


class Fake:
    def __init__(self, health=HEALTH, ready=READY):
        self.health, self.ready, self.urls, self.restarts = health, ready, [], []
        self.now = 1000.0

    def prober(self, url):
        self.urls.append(url)
        return self.health if url.endswith("/health") else self.ready

    def runner(self, project, service):
        self.restarts.append((project, service))
        return True

    def dog(self, tmp_path, **kw):
        return dw.Watchdog("mjobs", BASE, tmp_path, prober=self.prober, runner=self.runner,
                           clock=lambda: self.now, **kw)


def test_healthy_and_ready_takes_no_action(tmp_path):
    fake = Fake()
    state = fake.dog(tmp_path).check_once()
    assert state["status"] == "healthy" and fake.restarts == []
    assert fake.urls == [BASE + "/health", BASE + "/ready"]


def test_liveness_ok_but_readiness_refusal_is_unhealthy_not_ok(tmp_path):
    # A running process (/health 200) must not count as healthy when /ready refuses.
    fake = Fake(ready=degraded(scheduler=False))
    state = fake.dog(tmp_path).check_once()
    assert state["status"] == "restarted"
    assert fake.restarts == [("mjobs", "scheduler")]


def test_unreachable_health_restarts_only_api(tmp_path):
    fake = Fake(health=dw.Probe(None))
    fake.dog(tmp_path).check_once()
    assert fake.restarts == [("mjobs", "api")]


def test_missing_worker_restarts_only_that_workers_service(tmp_path):
    workers = dict(ALL_WORKERS, **{"mjobs-ai": False})
    fake = Fake(ready=degraded(worker=False, workers=workers))
    fake.dog(tmp_path).check_once()
    assert fake.restarts == [("mjobs", "ai-worker")]


@pytest.mark.parametrize("check", ["database", "queue", "configuration", "schema"])
def test_stateful_or_config_faults_are_reported_never_restarted(tmp_path, check):
    fake = Fake(ready=degraded(**{check: False}))
    state = fake.dog(tmp_path).check_once()
    assert fake.restarts == []
    assert state["status"] == "attention_needed" and check in state["report_only_checks"]


def test_runner_refuses_unowned_services_and_bad_project(monkeypatch):
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a))
    for project, service in [("mjobs", "postgres"), ("mjobs", "redis"), ("mjobs", "migrate"),
                             ("mjobs", "api; rm -rf /"), ("Bad Project", "api")]:
        with pytest.raises(dw.WatchdogError):
            dw.compose_runner(project, service)
    assert called == []
    assert not {"postgres", "redis", "migrate", "mock"} & dw.OWNED_SERVICES


def test_runner_uses_fixed_project_scoped_argv_without_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert dw.compose_runner("mjobs-personal", "api") is True
    assert seen["argv"] == ["docker", "compose", "-p", "mjobs-personal", "restart", "api"]
    assert not seen["kwargs"].get("shell")


def test_backoff_is_bounded_and_blocks_immediate_retry(tmp_path):
    assert dw.backoff_seconds(1) == 30 and dw.backoff_seconds(2) == 60
    assert dw.backoff_seconds(50) == dw.MAX_BACKOFF_SECONDS
    fake = Fake(health=dw.Probe(None))
    dog = fake.dog(tmp_path)
    dog.check_once()
    fake.now += 5
    assert dog.check_once()["status"] == "backing_off"
    assert len(fake.restarts) == 1
    fake.now += 60
    assert dog.check_once()["status"] == "restarted"
    assert len(fake.restarts) == 2


def test_retry_cap_stops_restarting_and_survives_supervisor_restart(tmp_path):
    fake = Fake(health=dw.Probe(None))
    dog = fake.dog(tmp_path, max_restarts=2)
    for _ in range(2):
        dog.check_once()
        fake.now += 10_000
    assert dog.check_once()["status"] == "gave_up"
    assert len(fake.restarts) == 2
    # A relaunched supervisor reloads the counters, so relaunching cannot bypass the cap.
    again = fake.dog(tmp_path, max_restarts=2)
    fake.now += 10_000
    assert again.check_once()["status"] == "gave_up"
    assert len(fake.restarts) == 2


def test_recovery_resets_counter(tmp_path):
    fake = Fake(health=dw.Probe(None))
    dog = fake.dog(tmp_path)
    dog.check_once()
    fake.health = HEALTH
    fake.now += 1
    assert dog.check_once()["status"] == "healthy"
    assert dw.read_state(tmp_path)["consecutive_restarts"] == 0


def test_state_persists_last_restart_reason_without_secrets(tmp_path):
    fake = Fake(ready=degraded(scheduler=False))
    fake.ready.body["secret"] = "hunter2-token"  # hostile response text must never reach state
    fake.dog(tmp_path).check_once()
    raw = (tmp_path / dw.STATE_FILE).read_text(encoding="utf-8")
    state = json.loads(raw)
    assert state["last_restart_reason"] == "worker_or_scheduler_not_ready"
    assert state["last_restart_services"] == ["scheduler"]
    assert "hunter2" not in raw
    assert dw.read_state(tmp_path)["total_restarts"] == 1


def test_duplicate_supervisor_is_refused_and_lock_is_released(tmp_path):
    first = dw.SingleInstanceLock(tmp_path)
    first.acquire()
    try:
        with pytest.raises(dw.AlreadyRunning):
            dw.SingleInstanceLock(tmp_path).acquire()
        fake = Fake()
        with pytest.raises(dw.AlreadyRunning):
            fake.dog(tmp_path).run(1, max_cycles=1, sleep=lambda s: None)
        assert fake.urls == []  # refused before any probe
    finally:
        first.release()
    with dw.SingleInstanceLock(tmp_path):
        pass


def test_run_loop_is_bounded_by_max_cycles_and_sleeps_between(tmp_path):
    fake = Fake()
    sleeps = []
    state = fake.dog(tmp_path).run(7, max_cycles=3, sleep=sleeps.append)
    assert state["status"] == "healthy" and sleeps == [7, 7]


@pytest.mark.parametrize("url", ["http://example.com", "https://127.0.0.1", "http://127.0.0.1@evil.test",
                                 "http://127.0.0.1:1/x", "http://10.0.0.5:18700"])
def test_non_loopback_or_non_bare_probe_targets_are_rejected(tmp_path, url):
    with pytest.raises(dw.WatchdogError):
        dw.Watchdog("mjobs", url, tmp_path)


def test_invalid_project_rejected(tmp_path):
    with pytest.raises(dw.WatchdogError):
        dw.Watchdog("../x", BASE, tmp_path)


def test_unexpected_ready_response_does_not_restart_workers(tmp_path):
    fake = Fake(ready=dw.Probe(500, {"junk": 1}))
    fake.dog(tmp_path).check_once()
    assert fake.restarts == [("mjobs", "api")]


def test_cli_status_with_no_state_and_no_action(tmp_path, capsys):
    assert dw.main(["status", "--state-dir", str(tmp_path)]) == 0
    assert "not_running_or_no_state" in capsys.readouterr().out


# --- review fixes: real /health and /ready contracts -------------------------------------------------
def redis_down():
    # runtime_routes leaves every worker and the scheduler False when Redis is unreachable.
    return degraded(queue=False, worker=False, scheduler=False, workers={q: False for q in ALL_WORKERS})


def test_redis_outage_restarts_nothing_and_is_reported(tmp_path):
    fake = Fake(ready=redis_down())
    state = fake.dog(tmp_path).check_once()
    assert fake.restarts == []
    assert state["status"] == "attention_needed" and state["reason"] == "dependency_outage"
    assert "queue" in state["report_only_checks"]


def test_postgres_outage_health_500_consults_ready_and_does_not_restart_api(tmp_path):
    fake = Fake(health=dw.Probe(500, None), ready=degraded(database=False, schema=False))
    state = fake.dog(tmp_path).check_once()
    assert fake.restarts == [] and state["reason"] == "dependency_outage"
    assert fake.urls == [BASE + "/health", BASE + "/ready"]


def test_health_500_with_unreachable_ready_restarts_api(tmp_path):
    fake = Fake(health=dw.Probe(500), ready=dw.Probe(None))
    fake.dog(tmp_path).check_once()
    assert fake.restarts == [("mjobs", "api")]


def test_health_500_with_ready_200_is_treated_as_api_fault(tmp_path):
    fake = Fake(health=dw.Probe(500), ready=READY)
    assert fake.dog(tmp_path).check_once()["reason"] == "health_failed"
    assert fake.restarts == [("mjobs", "api")]


def test_mixed_schema_fault_and_one_dead_worker_restarts_only_that_worker(tmp_path):
    workers = dict(ALL_WORKERS, **{"mjobs-document": False})
    fake = Fake(ready=degraded(schema=False, worker=False, workers=workers))
    state = fake.dog(tmp_path).check_once()
    assert fake.restarts == [("mjobs", "document-worker")]
    assert state["report_only_checks"] == ["schema"]


def test_partial_restart_failure_is_not_reported_as_restarted(tmp_path):
    workers = dict(ALL_WORKERS, **{"mjobs-ai": False, "mjobs-document": False})
    fake = Fake(ready=degraded(worker=False, workers=workers))
    fake.runner = lambda project, service: service == "ai-worker"
    state = fake.dog(tmp_path).check_once()
    assert state["status"] == "partially_restarted"
    assert state["last_restart_services"] == ["ai-worker"]
    assert state["last_restart_failed_services"] == ["document-worker"]
    none = Fake(ready=degraded(scheduler=False))
    none.runner = lambda project, service: False
    result = none.dog(tmp_path / "n").check_once()
    assert result["status"] == "restart_failed" and result["last_restart_services"] == []


@pytest.mark.parametrize("junk", [
    {"version": 1, "consecutive_restarts": "x", "next_restart_not_before": [], "total_restarts": None,
     "last_restart_services": "api", "last_restart_at": {}, "last_restart_reason": 5},
    {"version": 1, "consecutive_restarts": -3, "next_restart_not_before": float("nan"),
     "last_restart_services": ["postgres", 7]},
])
def test_malformed_state_fields_do_not_crash_startup(tmp_path, junk):
    (tmp_path / dw.STATE_FILE).write_text(json.dumps(junk), encoding="utf-8")
    fake = Fake(health=dw.Probe(None))
    state = fake.dog(tmp_path).check_once()
    assert state["status"] == "restarted" and state["total_restarts"] == 1
    assert state["last_restart_services"] == ["api"]


def test_corrupt_state_file_is_ignored(tmp_path):
    (tmp_path / dw.STATE_FILE).write_text("{not json", encoding="utf-8")
    assert fake_ok(tmp_path)["status"] == "healthy"


def fake_ok(tmp_path):
    return Fake().dog(tmp_path).check_once()


def test_http_prober_never_follows_redirects_or_uses_proxies(monkeypatch):
    import http.server
    import threading

    hits = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *a):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/health")
            self.end_headers()

        def log_message(self, *a):
            pass

    redirector = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    for server in (target, redirector):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    # A hostile system proxy must be ignored: pointing it at a dead port must not break the probe.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    try:
        probe = dw.http_prober(f"http://127.0.0.1:{redirector.server_port}/health")
        direct = dw.http_prober(f"http://127.0.0.1:{target.server_port}/health")
    finally:
        for server in (target, redirector):
            server.shutdown()
            server.server_close()
    assert probe.status == 302 and probe.body is None
    assert direct.status == 200 and direct.body == {"status": "ok"}
    assert hits == ["/health"], "only the direct request may reach the target; the 302 must not be followed"
