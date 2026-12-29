"""Post-outage recovery diagnostics, bounds, and readiness waits."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import httpx

from cli import compose_recovery as recovery


PROJECT = "mjobs-fixture-a1b2c3d4e5f6"
PORT = 23456
BASELINE = {
    "application_id": "application-fixture-1",
    "operation_id": "operation-baseline-1",
    "profile_id": "profile-fixture-1",
    "request_id": "ui-recovery-request-1",
    "confirmation": {"application_id": "application-fixture-1",
                     "receipt": "MOCK-application-fixture-1",
                     "submission_count": 1},
    "external_submission_enabled": False,
}


class _Response:
    def __init__(self, body=None, status_code=200):
        self._body = body or {}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError("unexpected failed fixture API response")

    def json(self, **kwargs):
        return json.loads(json.dumps(self._body), **kwargs)


class _FakeClock:
    def __init__(self):
        self.current = 0.0
        self.sleeps = []

    def now(self):
        return self.current

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.current += seconds


class OperationWaiterTests(unittest.TestCase):
    def test_terminal_non_completed_states_fail_fast_with_sanitized_details(self):
        for state in ("FAILED", "DEAD_LETTERED", "CANCELLED", "BLOCKED",
                      "DISCARDED", "unexpected private data"):
            with self.subTest(state=state):
                clock = _FakeClock()
                calls = []
                record = {
                    "state": state,
                    "error": "api_key=PRIVATE_SENTINEL",
                    "error_category": "SUPPLIER",
                    "current_step": "COLLECT_SOURCES",
                    "progress": 35,
                    "attempt_count": 2,
                    "retry_count": 1,
                    "params": {"secret": "PRIVATE_PARAMS"},
                }

                def read():
                    calls.append(True)
                    return record

                with self.assertRaises(recovery.OperationRecoveryError) as caught:
                    recovery.wait_for_operation_completion(
                        read, "operation-recovery-1", timeout_seconds=210,
                        clock=clock.now, sleep=clock.sleep)
                self.assertEqual(len(calls), 1)
                self.assertEqual(clock.sleeps, [])
                message = str(caught.exception)
                expected_state = (state if state in recovery.RECOVERY_KNOWN_OPERATION_STATES
                                  else "UNKNOWN")
                self.assertIn(expected_state, message)
                for expected in ("error_category=SUPPLIER",
                                 "current_step=COLLECT_SOURCES",
                                 "progress=35", "attempt_count=2", "retry_count=1"):
                    self.assertIn(expected, message)
                self.assertNotIn("PRIVATE", message)
                self.assertNotIn("params", message)
                self.assertEqual(caught.exception.operation_state["state"], expected_state)
                self.assertEqual(caught.exception.operation_state["error"], "[REDACTED]")
                self.assertEqual(caught.exception.operation_state["attempt_count"], 2)

    def test_pending_operation_polls_until_completed(self):
        clock = _FakeClock()
        states = iter(({"state": "QUEUED"}, {"state": "RUNNING"},
                       {"state": "RUNNING"}, {"state": "COMPLETED"}))
        reads = []

        def read():
            record = next(states)
            reads.append(record["state"])
            return record

        result = recovery.wait_for_operation_completion(
            read, "operation-recovery-1", timeout_seconds=5,
            clock=clock.now, sleep=clock.sleep)
        self.assertEqual(result, {"state": "COMPLETED"})
        self.assertEqual(reads, ["QUEUED", "RUNNING", "RUNNING", "COMPLETED"])
        self.assertEqual(clock.sleeps, [0.5, 0.5, 0.5])

    def test_timeout_uses_configurable_bound_and_reports_last_state_and_http_error(self):
        clock = _FakeClock()
        responses = iter(({"state": "RUNNING", "current_step": "INGEST",
                           "attempt_count": 1},))

        def read():
            try:
                return next(responses)
            except StopIteration:
                raise httpx.ReadTimeout("api_key=PRIVATE_HTTP_TOKEN")

        with self.assertRaises(recovery.OperationRecoveryTimeout) as caught:
            recovery.wait_for_operation_completion(
                read, "operation-recovery-1", timeout_seconds=1.25,
                clock=clock.now, sleep=clock.sleep)
        message = str(caught.exception)
        self.assertIn("within 1.25 seconds", message)
        self.assertIn("last state RUNNING", message)
        self.assertIn("current_step=INGEST", message)
        self.assertIn("ReadTimeout", message)
        self.assertNotIn("PRIVATE_HTTP_TOKEN", message)
        state = caught.exception.operation_state
        self.assertEqual(state["state"], "RUNNING")
        self.assertEqual(state["timeout_seconds"], 1.25)
        self.assertGreaterEqual(state["elapsed_seconds"], 1.25)
        self.assertGreater(state["poll_errors"], 0)
        self.assertNotIn("PRIVATE_HTTP_TOKEN", state["last_http_error"])
        self.assertGreaterEqual(sum(clock.sleeps), 1.25)
        self.assertLess(sum(clock.sleeps), 2.0)

    def test_default_and_env_configured_operation_timeout_bounds(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(recovery.RECOVERY_OPERATION_TIMEOUT_ENV, None)
            default = recovery.resolve_operation_timeout_seconds()
            self.assertEqual(default, recovery.DEFAULT_OPERATION_TIMEOUT_SECONDS)
            # No blind raise: keep the prior bound until stuck-vs-slow evidence exists.
            self.assertEqual(default, 120)
            with patch.dict(os.environ, {recovery.RECOVERY_OPERATION_TIMEOUT_ENV: "195"}):
                self.assertEqual(recovery.resolve_operation_timeout_seconds(), 195.0)
            with patch.dict(os.environ, {recovery.RECOVERY_OPERATION_TIMEOUT_ENV: "240"}):
                self.assertEqual(recovery.resolve_operation_timeout_seconds(), 240.0)
            for raw in ("0", "-3", "nan", "inf", "not-a-number"):
                with self.subTest(raw=raw), patch.dict(
                        os.environ, {recovery.RECOVERY_OPERATION_TIMEOUT_ENV: raw}):
                    with self.assertRaises(ValueError):
                        recovery.resolve_operation_timeout_seconds()
        self.assertEqual(recovery.resolve_operation_timeout_seconds(180), 180)

    def test_timeout_records_state_progress_history_for_stuck_vs_slow_evidence(self):
        clock = _FakeClock()
        responses = iter((
            {"state": "QUEUED", "progress": 0, "attempt_count": 0,
             "next_attempt_at": "2026-12-19T04:05:00Z"},
            {"state": "RUNNING", "progress": 10, "current_step": "COLLECT",
             "attempt_count": 1, "lease_expires_at": "2026-12-19T04:06:00Z"},
            {"state": "RUNNING", "progress": 10, "current_step": "COLLECT",
             "attempt_count": 1, "lease_expires_at": "2026-12-19T04:06:00Z"},
            {"state": "RUNNING", "progress": 80, "current_step": "PERSIST",
             "attempt_count": 1, "next_attempt_at": "2026-12-19T04:07:00Z"},
        ))
        last = [None]

        def read():
            last[0] = next(responses, last[0])
            return last[0]

        with self.assertRaises(recovery.OperationRecoveryTimeout) as caught:
            recovery.wait_for_operation_completion(
                read, "operation-recovery-1", timeout_seconds=1.5,
                clock=clock.now, sleep=clock.sleep)
        message = str(caught.exception)
        self.assertIn("last state RUNNING", message)
        self.assertIn("progress=80", message)
        self.assertIn("current_step=PERSIST", message)
        self.assertIn("next_attempt_at=2026-12-19T04:07:00Z", message)
        state = caught.exception.operation_state
        history = state["state_history"]
        self.assertEqual([entry["state"] for entry in history],
                         ["QUEUED", "RUNNING", "RUNNING"])
        self.assertEqual([entry["progress"] for entry in history], [0, 10, 80])
        self.assertEqual([entry["elapsed_seconds"] for entry in history],
                         [0.0, 0.5, 1.5])
        self.assertEqual(history[0]["next_attempt_at"], "2026-12-19T04:05:00Z")
        self.assertEqual(history[1]["lease_expires_at"], "2026-12-19T04:06:00Z")
        self.assertEqual(history[2]["next_attempt_at"], "2026-12-19T04:07:00Z")
        self.assertGreaterEqual(state["observed_samples"], 4)
        self.assertGreater(state["last_observed_elapsed_seconds"], 1.0)


class HealthWaitTests(unittest.TestCase):
    def test_health_wait_validates_identity_and_polls_until_healthy(self):
        clock = _FakeClock()
        probes = iter(({"status": "running", "health": "starting"},
                       {"status": "running", "health": "starting"},
                       {"status": "running", "health": "healthy"}))
        with patch.object(recovery, "compose",
                          return_value="container-redis-id\n") as compose, \
                patch.object(recovery, "inspect_container",
                             return_value={"status": "running"}) as inspect, \
                patch.object(recovery, "container_health",
                             side_effect=lambda _container_id: next(probes)) as health:
            result = recovery.wait_for_healthy_services(
                PROJECT, 18701, ("redis",), config_files=("compose.yml",),
                timeout_seconds=5, clock=clock.now, sleep=clock.sleep)
        self.assertEqual(result, {"redis": {"status": "running", "health": "healthy"}})
        self.assertEqual(compose.call_args.args[:5],
                         (PROJECT, 18701, "ps", "--all", "-q"))
        self.assertEqual(compose.call_args.args[5], "redis")
        self.assertEqual(inspect.call_args.args[:3],
                         (PROJECT, "redis", "container-redis-id"))
        self.assertIs(inspect.call_args.kwargs["require_running"], False)
        self.assertEqual(health.call_count, 3)
        self.assertEqual(clock.sleeps, [0.5, 0.5])

    def test_health_wait_times_out_with_last_probe_state(self):
        clock = _FakeClock()
        with patch.object(recovery, "compose", return_value="container-redis-id\n"), \
                patch.object(recovery, "inspect_container",
                             return_value={"status": "running"}), \
                patch.object(recovery, "container_health",
                             return_value={"status": "running", "health": "unhealthy"}):
            with self.assertRaises(TimeoutError) as caught:
                recovery.wait_for_healthy_services(
                    PROJECT, 18701, ("redis",), timeout_seconds=1.0,
                    clock=clock.now, sleep=clock.sleep)
        self.assertIn("redis", str(caught.exception))
        self.assertIn("unhealthy", str(caught.exception))
        self.assertIn("within 1 seconds", str(caught.exception))
        self.assertGreaterEqual(clock.current, 1.0)

    def test_unknown_service_is_rejected_before_docker_access(self):
        with patch.object(recovery, "compose") as compose:
            with self.assertRaises(ValueError):
                recovery.wait_for_healthy_services(PROJECT, 18701, ("not-a-service",))
            compose.assert_not_called()


class DiagnosticsSanitizationTests(unittest.TestCase):
    def test_diagnostics_capture_and_write_are_sanitized(self):
        logs = "\n".join((
            "redis | ready",
            "worker | token=PRIVATE_TOKEN_VALUE",
            "worker | contact user@example.com",
        ))
        container_snapshot = json.dumps([
            {"Service": "worker", "Name": "mjobs-fixture-worker-1",
             "State": "running", "Health": "healthy", "ExitCode": 0,
             "Command": "private --token=SECRET_COMMAND"},
            {"Service": "source-worker", "Name": "mjobs-fixture-source-worker-1",
             "State": "restarting", "Health": "starting", "ExitCode": 137},
        ])
        redis_snapshot = json.dumps({
            "queue_registry": ["rq:queue:mjobs-discovery"],
            "queues": {"mjobs-discovery": {"queued": 1, "wip": 0,
                                           "scheduled": 0, "deferred": 0}},
            "workers": ["rq:worker:fixture.1"],
            "operation_job": {"status": "queued"},
        })
        commands = []

        def compose(project, port, *arguments, **kwargs):
            commands.append((arguments, kwargs))
            if "logs" in arguments:
                return logs
            if "ps" in arguments:
                return container_snapshot
            return redis_snapshot

        with tempfile.TemporaryDirectory() as temporary:
            evidence = Path(temporary) / "ci-recovery.json"
            with patch.object(recovery, "compose", side_effect=compose):
                document = recovery.capture_recovery_diagnostics(
                    PROJECT, 18703,
                    failure="timeout api_key=PRIVATE_FAILURE_TOKEN",
                    operation_state={"state": "QUEUED",
                                     "error": "password=hunter2",
                                     "attempt_count": 1,
                                     "next_attempt_at": "2026-12-19T04:05:00Z",
                                     "lease_expires_at": "2026-12-19T04:06:00Z"},
                    operation_id="operation-recovery-1")
            path, error = recovery.write_recovery_diagnostics(evidence, document)
            self.assertIsNone(error)
            self.assertEqual(path.name, "ci-recovery-failure.json")
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["result"], "FAILED")
        self.assertEqual(payload["project_name"], PROJECT)
        self.assertEqual(payload["operation"]["state"], "QUEUED")
        self.assertEqual(payload["operation"]["error"], "[REDACTED]")
        self.assertEqual(payload["operation"]["next_attempt_at"], "2026-12-19T04:05:00Z")
        self.assertEqual(payload["operation"]["lease_expires_at"], "2026-12-19T04:06:00Z")
        self.assertEqual(payload["redis_snapshot"]["queues"]["mjobs-discovery"]["queued"], 1)
        self.assertEqual(payload["redis_snapshot"]["workers"], ["rq:worker:fixture.1"])
        self.assertEqual(payload["redis_snapshot"]["operation_job"], {"status": "queued"})
        containers = payload["containers"]["containers"]
        self.assertEqual(containers[0], {
            "service": "worker", "name": "mjobs-fixture-worker-1",
            "state": "running", "health": "healthy", "exit_code": 0,
            "restart_count": None,
        })
        self.assertEqual(containers[1]["service"], "source-worker")
        self.assertNotIn("Command", containers[0])
        self.assertIn("redis | ready", payload["compose_logs"]["text"])
        self.assertNotIn("PRIVATE_TOKEN_VALUE", payload["compose_logs"]["text"])
        self.assertNotIn("user@example.com", payload["compose_logs"]["text"])
        self.assertNotIn("PRIVATE_FAILURE_TOKEN", json.dumps(payload))
        self.assertNotIn("hunter2", json.dumps(payload))
        self.assertNotIn("SECRET_COMMAND", json.dumps(payload))
        self.assertTrue(payload["compose_logs"]["sanitized"])
        logs_command = next(arguments for arguments, _ in commands if "logs" in arguments)
        self.assertIn("logs", logs_command)
        self.assertIn("--no-color", logs_command)
        self.assertIn(str(recovery.RECOVERY_DIAGNOSTIC_LOG_TAIL), logs_command)
        self.assertEqual(
            logs_command[logs_command.index("--tail") + 1],
            str(recovery.RECOVERY_DIAGNOSTIC_LOG_TAIL))
        ps_command = next(arguments for arguments, _ in commands if "ps" in arguments)
        self.assertIn("--format", ps_command)
        self.assertIn("json", ps_command)
        redis_command = next(arguments for arguments, _ in commands if "exec" in arguments)
        self.assertEqual(redis_command[-1], "operation-recovery-1")
        self.assertIn("MJOBS_REDIS_URL", " ".join(redis_command))

    def test_snapshot_capture_handles_malformed_and_failed_commands(self):
        with patch.object(recovery, "compose", return_value="not json\n") as compose:
            self.assertEqual(recovery.capture_redis_snapshot(PROJECT, 18703),
                             {"error": "Redis snapshot output was malformed"})
            self.assertEqual(recovery.capture_container_snapshot(PROJECT, 18703),
                             {"error": "Container snapshot output was malformed"})
        with patch.object(recovery, "compose",
                          side_effect=RuntimeError("Project Compose action failed with exit code 1")):
            self.assertIn("failed with exit code 1",
                          recovery.capture_redis_snapshot(PROJECT, 18703)["error"])
            self.assertIn("failed with exit code 1",
                          recovery.capture_container_snapshot(PROJECT, 18703)["error"])
        ndjson = "\n".join((
            json.dumps({"Service": "redis", "State": "running", "Health": "healthy"}),
            json.dumps({"Service": "api", "State": "running", "Health": "unhealthy"}),
        ))
        with patch.object(recovery, "compose", return_value=ndjson):
            snapshot = recovery.capture_container_snapshot(PROJECT, 18703)
        self.assertEqual([row["service"] for row in snapshot["containers"]],
                         ["redis", "api"])
        secret_snapshot = json.dumps({
            "queues": {"mjobs-discovery": {"queued": 0}},
            "workers": ["worker token=PRIVATE_WORKER_TOKEN"],
            "operation_job": None,
        })
        with patch.object(recovery, "compose", return_value=secret_snapshot):
            sanitized = recovery.capture_redis_snapshot(PROJECT, 18703)
        self.assertNotIn("PRIVATE_WORKER_TOKEN", json.dumps(sanitized))

    def test_log_tail_is_bounded(self):
        text, truncated = recovery.sanitize_compose_logs("a\nb\nc\nd", max_chars=5)
        self.assertTrue(truncated)
        self.assertEqual(len(text), 5)
        self.assertTrue(text.endswith("d"))


class _FakeRecoveryRuntime:
    def __init__(self, operation_states, *, logs_text="", redis_health_sequence=None,
                 unhealthy_services=(), worker_restart_count=2,
                 readiness_statuses=None, discovery_state="QUEUED"):
        self.events = []
        self.http_calls = []
        self.compose_commands = []
        self.worker_recreated = False
        self.redis_out = False
        self.after_redis_start = False
        self.operation_states = iter(operation_states)
        self.last_operation_state = operation_states[0]
        self.logs_text = logs_text
        self.redis_health_sequence = list(redis_health_sequence or ())
        self.redis_health_index = 0
        self.unhealthy_services = set(unhealthy_services)
        self.worker_restart_count = worker_restart_count
        self.readiness_statuses = (list(readiness_statuses)
                                   if readiness_statuses is not None else None)
        self.ready_index = 0
        self.discovery_state = discovery_state
        self.container_snapshot = json.dumps([
            {"Service": "worker", "Name": "mjobs-fixture-worker-1",
             "State": "running", "Health": "healthy", "ExitCode": 0},
            {"Service": "source-worker", "Name": "mjobs-fixture-source-worker-1",
             "State": "running", "Health": "starting", "ExitCode": 0},
        ])
        self.redis_snapshot = json.dumps({
            "queue_registry": ["rq:queue:mjobs-discovery"],
            "queues": {"mjobs-discovery": {"queued": 1, "wip": 0,
                                           "scheduled": 0, "deferred": 0}},
            "workers": ["rq:worker:fixture.1"],
            "operation_job": {"status": "queued"},
        })
        self.ready_responses = iter((
            _Response({"checks": {"queue": False}}, status_code=503),
            _Response({"checks": {"queue": True}}),
            _Response({"checks": {"queue": True}}),
        ))

    def request(self, method, path, **kwargs):
        self.http_calls.append((method, path, kwargs))
        self.events.append(("http", method, path))
        if method == "GET" and path == "/operations/operation-recovery-1":
            state = next(self.operation_states, self.last_operation_state)
            self.last_operation_state = state
            return _Response(state)
        if (method == "GET" and path
                == "/profiles/profile-fixture-1/applications/application-fixture-1"):
            return _Response({"state": "CONFIRMED",
                              "confirmation": BASELINE["confirmation"]})
        if method == "GET" and path == "/operations/operation-baseline-1":
            return _Response({"state": "COMPLETED"})
        if (method == "GET"
                and path.endswith("/mock-runs/" + BASELINE["request_id"])):
            return _Response({"operation_id": BASELINE["operation_id"],
                              "state": "COMPLETED",
                              "external_submission_enabled": False})
        if method == "POST" and path == "/discovery":
            return _Response({"state": self.discovery_state,
                              "operation_id": "operation-recovery-1"})
        if method == "PUT" and path == "/profiles":
            return _Response({})
        if method == "POST" and path.endswith("/mock-run"):
            return _Response({"operation_id": BASELINE["operation_id"],
                              "state": "COMPLETED", "replayed": True,
                              "external_submission_enabled": False})
        raise AssertionError(f"unexpected HTTP request: {method} {path}")

    def get(self, path, **kwargs):
        self.http_calls.append(("GET", path, kwargs))
        if self.readiness_statuses is not None:
            status = self.readiness_statuses[
                min(self.ready_index, len(self.readiness_statuses) - 1)]
            self.ready_index += 1
            return _Response({"checks": {"queue": status != 503}},
                             status_code=status)
        return next(self.ready_responses)

    def run_bounded(self, command, *, timeout, action, environment=None):
        self.events.append(("docker", tuple(command)))
        if command[:2] == ["docker", "compose"]:
            self.compose_commands.append(list(command))
            if "stop" in command and "redis" in command:
                self.redis_out = True
            if "start" in command and "redis" in command:
                self.redis_out = False
                self.after_redis_start = True
            if "up" in command and command[-1] == "worker":
                self.worker_recreated = True
            if "logs" in command:
                return self.logs_text
            if "ps" in command and "--format" in command:
                return self.container_snapshot
            if "ps" in command:
                service = command[-1]
                if service == "worker" and self.worker_recreated:
                    return "replacement-fixture-worker\n"
                return "container-fixture-" + service + "\n"
            if "exec" in command:
                if "MJOBS_REDIS_URL" in " ".join(command):
                    return self.redis_snapshot
                return json.dumps(BASELINE["confirmation"])
            return ""
        if command[:2] == ["docker", "inspect"]:
            container = command[-1]
            if container == "container-fixture-worker" and self.worker_recreated:
                raise RuntimeError("Inspect recovery container failed with exit code 1")
            service = ("worker" if container == "replacement-fixture-worker"
                       else container.removeprefix("container-fixture-"))
            if ".State.Health" in command[3]:
                if service == "api":
                    health = "unhealthy" if self.redis_out else "healthy"
                    return f"running|{health}\n"
                if service == "redis" and self.after_redis_start:
                    if self.redis_health_index < len(self.redis_health_sequence):
                        health = self.redis_health_sequence[self.redis_health_index]
                        self.redis_health_index += 1
                        return f"running|{health}\n"
                if service in self.unhealthy_services and self.after_redis_start:
                    return "running|starting\n"
                return "running|healthy\n"
            labels = {
                "com.docker.compose.project": PROJECT,
                "com.docker.compose.service": service,
                "com.docker.compose.project.config_files":
                    recovery.expected_config_files_label(
                        recovery.resolve_compose_files()),
                "com.docker.compose.project.working_dir":
                    str(recovery.REPOSITORY_ROOT.resolve()),
            }
            restart_count = (self.worker_restart_count
                             if container == "replacement-fixture-worker" else 1)
            return json.dumps(labels) + f"|{restart_count}|running\n"
        raise AssertionError(f"unexpected subprocess target: {command!r}")

    def execute(self, baseline_path, evidence_path, **kwargs):
        client = MagicMock()
        client.__enter__.return_value = client
        client.request.side_effect = self.request
        client.get.side_effect = self.get
        with patch.dict(os.environ, {"COMPOSE_FILE": ""}), \
                patch.object(recovery.httpx, "Client", return_value=client), \
                patch.object(recovery, "_run_bounded", side_effect=self.run_bounded), \
                patch.object(recovery.subprocess, "Popen",
                             side_effect=AssertionError("subprocess must be stubbed")):
            recovery.run(baseline_path, evidence_path, PROJECT, PORT, **kwargs)


class FakeRecoveryFlowTests(unittest.TestCase):
    def test_run_waits_for_redis_then_worker_health_before_operation_completion(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "QUEUED"}, {"state": "COMPLETED"}],
            redis_health_sequence=["starting"])
        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "evidence.json"
            baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
            runtime.execute(baseline_path, evidence_path)
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(evidence["result"], "PASS")
            self.assertFalse(recovery.recovery_failure_evidence_path(evidence_path).exists())

        events = runtime.events
        start_redis = next(
            index for index, event in enumerate(events)
            if event[0] == "docker" and "start" in event[1]
            and "redis" in event[1])
        start_workers = next(
            index for index, event in enumerate(events)
            if event[0] == "docker" and "start" in event[1]
            and "worker" in event[1] and "source-worker" in event[1])
        first_operation_poll = next(
            index for index, event in enumerate(events)
            if event == ("http", "GET", "/operations/operation-recovery-1"))
        self.assertLess(start_redis, start_workers)
        self.assertLess(start_workers, first_operation_poll)

        def inspections_indices(start, stop, *, container, format_marker):
            return [
                index for index in range(start + 1, stop)
                if events[index][0] == "docker"
                and events[index][1][:2] == ("docker", "inspect")
                and format_marker in events[index][1][3]
                and events[index][1][-1] == container
            ]

        self.assertTrue(inspections_indices(
            start_redis, start_workers, container="container-fixture-redis",
            format_marker=".Config.Labels"))
        self.assertGreaterEqual(len(inspections_indices(
            start_redis, start_workers, container="container-fixture-redis",
            format_marker=".State.Health")), 2)
        self.assertTrue(inspections_indices(
            start_workers, first_operation_poll, container="replacement-fixture-worker",
            format_marker=".Config.Labels"))
        self.assertTrue(inspections_indices(
            start_workers, first_operation_poll, container="replacement-fixture-worker",
            format_marker=".State.Health"))
        self.assertTrue(inspections_indices(
            start_workers, first_operation_poll, container="container-fixture-source-worker",
            format_marker=".Config.Labels"))
        self.assertTrue(inspections_indices(
            start_workers, first_operation_poll, container="container-fixture-source-worker",
            format_marker=".State.Health"))
        operation_polls = [call for call in runtime.http_calls
                           if call[1] == "/operations/operation-recovery-1"]
        self.assertEqual(len(operation_polls), 2)

    def test_run_timeout_saves_sanitized_diagnostics_with_compose_logs(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "QUEUED", "attempt_count": 0, "current_step": "WAITING",
              "progress": 15}],
            logs_text=("\n".join((
                "worker | token=PRIVATE_CI_TOKEN",
                "redis | READY",
                "worker | contact private@example.com",
            )) + "\n"))
        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "ci-backup-recovery.json"
            baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
            with self.assertRaises(recovery.OperationRecoveryTimeout) as caught:
                runtime.execute(baseline_path, evidence_path,
                                operation_timeout_seconds=0.25)
            self.assertFalse(evidence_path.exists())
            diagnostics_path = Path(temporary) / "ci-backup-recovery-failure.json"
            self.assertTrue(diagnostics_path.is_file())
            message = str(caught.exception)
            self.assertIn("diagnostics saved to", message)
            self.assertIn("QUEUED", message)
            self.assertIn("progress=15", message)
            self.assertNotIn("PRIVATE_CI_TOKEN", message)
            payload = json.loads(diagnostics_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["result"], "FAILED")
        self.assertEqual(payload["operation"]["state"], "QUEUED")
        self.assertEqual(payload["operation"]["timeout_seconds"], 0.25)
        self.assertEqual(payload["operation"]["current_step"], "WAITING")
        self.assertEqual(payload["operation"]["state_history"][0]["progress"], 15)
        self.assertIn("redis | READY", payload["compose_logs"]["text"])
        self.assertNotIn("PRIVATE_CI_TOKEN", json.dumps(payload))
        self.assertNotIn("private@example.com", json.dumps(payload))
        self.assertTrue(any("logs" in command for command in runtime.compose_commands))
        self.assertTrue(any("start" in command for command in runtime.compose_commands[-1:]))

    def test_run_terminal_state_fails_fast_and_writes_diagnostics(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "DEAD_LETTERED", "error": "RETRY_LIMIT",
              "attempt_count": 3, "current_step": "DISCOVER", "progress": 40,
              "next_attempt_at": "2026-12-19T04:07:00Z",
              "lease_expires_at": "2026-12-19T04:06:00Z"}],
            logs_text="worker | fatal token=PRIVATE_TERMINAL_TOKEN\n")
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "evidence.json"
            baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
            with self.assertRaises(recovery.OperationRecoveryError) as caught:
                runtime.execute(baseline_path, evidence_path)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 5)
            self.assertFalse(evidence_path.exists())
            diagnostics_path = Path(temporary) / "evidence-failure.json"
            self.assertTrue(diagnostics_path.is_file())
            payload = json.loads(diagnostics_path.read_text(encoding="utf-8"))
        message = str(caught.exception)
        self.assertIn("DEAD_LETTERED", message)
        self.assertIn("attempt_count=3", message)
        self.assertNotIn("PRIVATE_TERMINAL_TOKEN", message)
        self.assertEqual(payload["operation"]["state"], "DEAD_LETTERED")
        self.assertEqual(payload["operation"]["error"], "RETRY_LIMIT")
        self.assertEqual(payload["operation"]["next_attempt_at"], "2026-12-19T04:07:00Z")
        self.assertEqual(payload["operation"]["lease_expires_at"], "2026-12-19T04:06:00Z")
        self.assertEqual(payload["redis_snapshot"]["queues"]["mjobs-discovery"]["queued"], 1)
        self.assertTrue(payload["containers"]["containers"])
        self.assertNotIn("PRIVATE_TERMINAL_TOKEN", json.dumps(payload))
        operation_polls = [call for call in runtime.http_calls
                           if call[1] == "/operations/operation-recovery-1"]
        self.assertEqual(len(operation_polls), 1)

    def execute_failure(self, runtime, expected_exception, *,
                        evidence_name="evidence.json", wait_seconds=0.05, **kwargs):
        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / evidence_name
            baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
            with patch.object(recovery, "DEFAULT_RECOVERY_WAIT_SECONDS", wait_seconds):
                with self.assertRaises(expected_exception) as caught:
                    runtime.execute(baseline_path, evidence_path, **kwargs)
            diagnostics_path = recovery.recovery_failure_evidence_path(evidence_path)
            payload = (json.loads(diagnostics_path.read_text(encoding="utf-8"))
                       if diagnostics_path.is_file() else None)
            return caught.exception, payload, evidence_path.exists(), runtime

    def test_run_redis_health_timeout_writes_diagnostics(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "QUEUED", "current_step": "WAIT", "progress": 0,
              "next_attempt_at": "2026-12-19T04:05:00Z",
              "lease_expires_at": "2026-12-19T04:06:00Z"}],
            logs_text="redis | LOADING\nworker | token=PRIVATE_REDIS_TIMEOUT\n",
            redis_health_sequence=["starting"] * 1000)
        error, payload, evidence_exists, runtime = self.execute_failure(
            runtime, TimeoutError)
        self.assertFalse(evidence_exists)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["result"], "FAILED")
        self.assertIn("redis health was not ready", str(error))
        self.assertIn("diagnostics saved to", str(error))
        self.assertEqual(payload["operation"]["state"], "QUEUED")
        self.assertEqual(payload["operation"]["next_attempt_at"], "2026-12-19T04:05:00Z")
        self.assertEqual(payload["operation"]["lease_expires_at"],
                         "2026-12-19T04:06:00Z")
        self.assertEqual(payload["redis_snapshot"]["operation_job"], {"status": "queued"})
        self.assertTrue(payload["containers"]["containers"])
        self.assertIn("redis | LOADING", payload["compose_logs"]["text"])
        self.assertNotIn("PRIVATE_REDIS_TIMEOUT", json.dumps(payload))
        self.assertIn("start", runtime.compose_commands[-1])

    def test_run_worker_and_source_worker_health_timeouts_write_diagnostics(self):
        for service in ("worker", "source-worker"):
            with self.subTest(service=service):
                runtime = _FakeRecoveryRuntime(
                    [{"state": "QUEUED", "current_step": "WAIT",
                      "next_attempt_at": "2026-12-19T04:05:00Z",
                      "lease_expires_at": None}],
                    logs_text="worker | waiting\n",
                    unhealthy_services=(service,))
                error, payload, evidence_exists, _ = self.execute_failure(
                    runtime, TimeoutError)
                self.assertFalse(evidence_exists)
                self.assertIsNotNone(payload)
                self.assertIn(service, str(error))
                self.assertIn("health was not ready", str(error))
                self.assertIn("diagnostics saved to", str(error))
                self.assertEqual(payload["operation"]["state"], "QUEUED")
                self.assertEqual(payload["operation"]["next_attempt_at"],
                                 "2026-12-19T04:05:00Z")
                self.assertIn("worker | waiting", payload["compose_logs"]["text"])
                self.assertEqual(payload["redis_snapshot"]["queues"]["mjobs-discovery"]["queued"], 1)

    def test_run_worker_restart_wait_timeout_writes_diagnostics(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "QUEUED", "current_step": "WAIT", "progress": 0,
              "next_attempt_at": "2026-12-19T04:05:00Z", "lease_expires_at": None}],
            logs_text="worker | restart-test\n",
            worker_restart_count=1)
        error, payload, evidence_exists, _ = self.execute_failure(
            runtime, TimeoutError)
        self.assertFalse(evidence_exists)
        self.assertIsNotNone(payload)
        self.assertIn("Project recovery did not complete within", str(error))
        self.assertIn("diagnostics saved to", str(error))
        self.assertEqual(payload["operation"]["state"], "QUEUED")
        self.assertEqual(payload["operation"]["next_attempt_at"], "2026-12-19T04:05:00Z")
        self.assertIn("worker | restart-test", payload["compose_logs"]["text"])
        self.assertTrue(payload["containers"]["containers"])

    def test_run_readiness_timeout_writes_diagnostics(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "QUEUED"}, {"state": "COMPLETED"}],
            logs_text="api | not ready\n",
            readiness_statuses=[503])
        error, payload, evidence_exists, _ = self.execute_failure(
            runtime, TimeoutError)
        self.assertFalse(evidence_exists)
        self.assertIsNotNone(payload)
        self.assertIn("Project recovery did not complete within", str(error))
        self.assertIn("diagnostics saved to", str(error))
        self.assertEqual(payload["operation"]["state"], "COMPLETED")
        self.assertIn("api | not ready", payload["compose_logs"]["text"])
        self.assertIn("redis_snapshot", payload)

    def test_run_post_stop_failure_before_operation_writes_diagnostics(self):
        runtime = _FakeRecoveryRuntime(
            [{"state": "QUEUED"}],
            logs_text="api | profile failure\n",
            discovery_state="FAILED")
        error, payload, evidence_exists, _ = self.execute_failure(
            runtime, AssertionError)
        self.assertFalse(evidence_exists)
        self.assertIsNotNone(payload)
        self.assertIn("diagnostics saved to", str(error))
        self.assertEqual(payload["operation"], {})
        self.assertIn("api | profile failure", payload["compose_logs"]["text"])
        self.assertTrue(payload["containers"]["containers"])
        self.assertIn("queues", payload["redis_snapshot"])


if __name__ == "__main__":
    unittest.main()
