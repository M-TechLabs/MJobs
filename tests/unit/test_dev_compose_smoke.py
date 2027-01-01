"""No-Docker safety tests for the local disposable Compose smoke runner."""
from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import dev_fixture_guard as guard
from tools.dev import compose_smoke as smoke


class FakeWatchdog:
    def __init__(self) -> None:
        self.terminated = False

    def poll(self):
        return None

    def terminate(self) -> None:
        self.terminated = True


class FakeSubprocess:
    """Offline Docker Compose subprocess double keyed by command shape."""

    def __init__(self, *, docker_fail=False, existing=False, e2e_returncode=0,
                 cleanup_token=None, up_returncode=0, inject_secret=False,
                 interrupt_on_e2e=False, write_evidence=True,
                 evidence_payload=None, restart_returncode=0,
                 stale_restart_services=(), unhealthy_restart_services=(),
                 stopped_restart_services=(), interrupt_on_restart=False):
        self.calls = []
        self.docker_fail = docker_fail
        self.existing = existing
        self.e2e_returncode = e2e_returncode
        self.cleanup_token = cleanup_token
        self.up_returncode = up_returncode
        self.inject_secret = inject_secret
        self.interrupt_on_e2e = interrupt_on_e2e
        self.write_evidence = write_evidence
        self.evidence_payload = evidence_payload
        self.restart_returncode = restart_returncode
        self.stale_restart_services = set(stale_restart_services)
        self.unhealthy_restart_services = set(unhealthy_restart_services)
        self.stopped_restart_services = set(stopped_restart_services)
        self.interrupt_on_restart = interrupt_on_restart
        self.restart_generation = 0
        self.runtime_ids = {
            service: f"{index + 1:012x}"
            for index, service in enumerate(smoke.RESTART_SERVICES)
        }
        self.up_done = False
        self.up_succeeded = False
        self.up_env = None

    def completed(self, command, returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    def runtime_line(self, container_id):
        service = next(
            (name for name, value in self.runtime_ids.items() if value == container_id),
            None,
        )
        if service is None:
            raise AssertionError(f"unexpected runtime container id: {container_id}")
        assert self.up_env is not None
        project = self.up_env["COMPOSE_PROJECT_NAME"]
        index = list(smoke.RESTART_SERVICES).index(service) + 1
        stale = self.restart_generation == 0 or service in self.stale_restart_services
        base_pid = 1000 if stale else 2000
        base_second = 0 if stale else 10
        state = "running"
        health = "healthy"
        pid = base_pid + index
        if service in self.stopped_restart_services:
            state, health, pid = "exited", "", 0
        elif service in self.unhealthy_restart_services:
            health = "unhealthy"
        started_at = f"2026-12-28T00:00:{base_second + index:02d}.000000000Z"
        return (
            f"{project}|{service}|{container_id}|{pid}|{state}|{health}|{started_at}"
        )

    def __call__(self, command, **kwargs):
        command = list(command)
        self.calls.append((command, kwargs))
        if command[0] == "docker":
            args = command[1:]
            if args[:1] == ["info"]:
                if self.docker_fail:
                    return self.completed(command, 1, "", "permission denied")
                return self.completed(command, 0, "27.0.0\n")
            if args[:2] == ["compose", "version"]:
                return self.completed(command, 0, "2.29.0\n")
            if args[:2] == ["ps", "-aq"]:
                if not self.up_done:
                    return self.completed(command, 0, "existing-cid\n" if self.existing else "")
                if not self.up_succeeded:
                    return self.completed(command, 0, "")
                return self.completed(command, 0, "smoke-cid\n")
            if args[:1] == ["compose"] and "ps" in args and "--all" in args:
                if not self.up_done or not self.up_succeeded:
                    return self.completed(command, 0, "")
                ids = "\n".join(
                    self.runtime_ids[service] for service in smoke.RESTART_SERVICES
                ) + "\n"
                return self.completed(command, 0, ids)
            if args[:1] == ["inspect"]:
                format_index = args.index("--format") + 1
                template = args[format_index]
                if "State.Pid" in template:
                    return self.completed(
                        command, 0,
                        "\n".join(
                            self.runtime_line(container_id)
                            for container_id in args[format_index + 1:]
                        ) + "\n",
                    )
                if not self.up_done:
                    return self.completed(
                        command, 0, json.dumps({"com.docker.compose.service": "api"}) + "\n"
                    )
                assert args[-1] == "smoke-cid"
                assert self.up_env is not None
                token = self.cleanup_token or self.up_env["MJOBS_DEV_GUARD_TOKEN"]
                labels = {
                    "com.docker.compose.project": self.up_env["COMPOSE_PROJECT_NAME"],
                    "com.mjobs.dev.guard": token,
                    "com.docker.compose.service": "api",
                    "com.mjobs.dev.expires": self.up_env["MJOBS_DEV_GUARD_EXPIRES"],
                }
                return self.completed(command, 0, json.dumps(labels) + "\n")
            if args[:2] in (["volume", "ls"], ["network", "ls"]):
                return self.completed(command, 0, "")
            if args[:1] == ["compose"] and "up" in args:
                self.up_done = True
                self.up_env = dict(kwargs["env"])
                self.up_succeeded = self.up_returncode == 0
                return self.completed(command, self.up_returncode, "", "boom")
            if args[:1] == ["compose"] and "restart" in args:
                if self.interrupt_on_restart:
                    raise KeyboardInterrupt
                if self.restart_returncode:
                    return self.completed(command, self.restart_returncode, "", "restart failed")
                self.restart_generation += 1
                return self.completed(command, 0, "")
            if args[:1] == ["compose"] and "down" in args:
                return self.completed(command, 0, "")
            raise AssertionError(f"unexpected Docker command: {command}")
        stdout = "fictional mock evidence\n"
        stderr = ""
        if self.interrupt_on_e2e:
            raise KeyboardInterrupt
        if self.inject_secret:
            stdout += "leak? " + kwargs["env"]["POSTGRES_PASSWORD"] + "\n"
            stderr = "leak? " + kwargs["env"]["MJOBS_CREDENTIAL_ENCRYPTION_KEY"] + "\n"
        if self.e2e_returncode == 0 and self.write_evidence:
            evidence_path = Path(command[command.index("--evidence") + 1])
            evidence_path.parent.mkdir(parents=True, exist_ok=True)
            payload = self.evidence_payload
            if callable(payload):
                payload = payload()
            if payload is None:
                payload = valid_evidence()
            evidence_path.write_text(json.dumps(payload), encoding="utf-8")
        return self.completed(command, self.e2e_returncode, stdout, stderr)


def valid_evidence():
    application_id = "a" * 64
    operation_id = "b" * 64
    profile_id = "e2e-fictional-0123456789ab"
    confirmation = {
        "application_id": application_id,
        "requisition": "B",
        "receipt": "MOCK-" + application_id[:16],
        "timestamp": "2026-12-28T00:00:00+00:00",
        "confirmation_url": "http://127.0.0.1:12345/ats/submit/B",
        "confirmation_text": "Thank you for applying. Application received.",
        "reference_number": "MOCK-" + application_id[:16],
        "submission_count": 1,
    }
    return {
        "result": "PASS",
        "target": "PostgreSQL/Redis/RQ controlled mock application spine",
        "timestamp": "2026-12-28T00:00:00+00:00",
        "command": "python -m cli.mock_e2e --api http://127.0.0.1:12345",
        "application_id": application_id,
        "operation_id": operation_id,
        "profile_id": profile_id,
        "canonical_jobs": 2,
        "preparation_operation": {
            "id": "c" * 64, "kind": "PREPARE", "state": "COMPLETED",
            "attempt_count": 1, "started_at": "2026-12-28T00:00:00+00:00",
            "completed_at": "2026-12-28T00:00:01+00:00",
        },
        "documents": [
            {
                "id": "d" * 64,
                "kind": "resume",
                "version": 1,
                "files": {
                    "docx": "path/resume.docx",
                    "pdf": "path/resume.pdf",
                    "txt": "path/resume.txt",
                },
                "sha256": {"docx": "1" * 64, "pdf": "2" * 64, "txt": "3" * 64},
                "bytes": {"docx": 1, "pdf": 2, "txt": 3},
                "pdf_pages": 1,
            },
            {
                "id": "e" * 64,
                "kind": "cover-letter",
                "version": 1,
                "files": {
                    "docx": "path/cover-letter.docx",
                    "pdf": "path/cover-letter.pdf",
                    "txt": "path/cover-letter.txt",
                },
                "sha256": {"docx": "4" * 64, "pdf": "5" * 64, "txt": "6" * 64},
                "bytes": {"docx": 4, "pdf": 5, "txt": 6},
                "pdf_pages": 1,
            },
        ],
        "confirmation": confirmation,
        "trace": ["GENERATE_DOCUMENTS", "PREPARE_APPLICATION", "SUBMIT"],
        "external_submission_enabled": False,
    }


class ComposeSmokeSafetyTests(unittest.TestCase):
    PROJECT = "mjobs-fixture-012345abcdef"

    def invoke(self, argv, fake, watchdog=None, patch_watchdog=True, patch_restart=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        watchdog = watchdog or FakeWatchdog()
        with ExitStack() as stack:
            stack.enter_context(patch("subprocess.run", side_effect=fake))
            for name in ("RESTART_RUNTIME_TIMEOUT_SECONDS",
                         "RESTART_RUNTIME_POLL_SECONDS"):
                if hasattr(smoke, name):
                    stack.enter_context(patch.object(smoke, name, 0))
            stack.enter_context(redirect_stdout(stdout))
            stack.enter_context(redirect_stderr(stderr))
            if patch_watchdog:
                with patch.object(smoke, "_spawn_watchdog", return_value=watchdog) as spawn:
                    if patch_restart and hasattr(smoke, "verify_restart_readback"):
                        with patch.object(
                                smoke, "wait_for_restart_ready",
                                return_value={"status": "ready"}), \
                                patch.object(
                                    smoke, "verify_restart_readback",
                                    return_value={
                                        "result": "PASS", "state": "CONFIRMED",
                                        "provider_receipt_verified": True,
                                    }):
                            code = smoke.main(argv)
                    else:
                        code = smoke.main(argv)
            else:
                with patch.object(smoke, "_spawn_watchdog",
                                  side_effect=AssertionError("watchdog must not start")) as spawn:
                    code = smoke.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), spawn, watchdog

    def test_requires_explicit_yes_before_any_subprocess(self):
        fake = FakeSubprocess()
        code, stdout, stderr, spawn, _ = self.invoke([], fake, patch_watchdog=False)
        self.assertEqual(code, smoke.EXIT_USAGE)
        self.assertEqual(fake.calls, [])
        self.assertIn("--yes", stderr)
        spawn.assert_not_called()

    def test_refuses_live_mjobs_micro_and_non_allowlisted_projects(self):
        for name in ("mjobs-micro", "mjobs", "mjobs-personal",
                     "mjobs-fixture-ABC123456789", "mjobs-fixture-1234567890a",
                     "mjobs-fixture-1234567890abc",
                     "other-fixture-012345abcdef", "../mjobs-micro", ""):
            with self.subTest(name=name):
                fake = FakeSubprocess()
                code, stdout, stderr, spawn, _ = self.invoke(
                    ["--yes", "--project-name", name, "--port", "18999"],
                    fake, patch_watchdog=False,
                )
                self.assertEqual(code, smoke.EXIT_USAGE)
                self.assertEqual(fake.calls, [])
                self.assertIn("Refusing", stderr)
                if name == "mjobs-micro":
                    self.assertIn("mjobs-micro", stderr)
                spawn.assert_not_called()

    def test_generated_project_is_allowlisted_and_not_inherited_from_environment(self):
        generated = smoke.resolve_project_name(None)
        self.assertRegex(generated, r"^mjobs-fixture-[0-9a-f]{12}$")
        self.assertNotEqual(generated, smoke.LIVE_PROJECT)
        with self.assertRaises(smoke.SmokeRefusal):
            smoke.validate_project_name("mjobs-micro")

    def test_reserved_and_invalid_ports_refused_before_subprocess(self):
        for port in (18700, 18701, 18801, 80, 70000):
            with self.subTest(port=port):
                fake = FakeSubprocess()
                code, stdout, stderr, spawn, _ = self.invoke(
                    ["--yes", "--project-name", self.PROJECT, "--port", str(port)],
                    fake, patch_watchdog=False,
                )
                self.assertEqual(code, smoke.EXIT_USAGE)
                self.assertEqual(fake.calls, [])
                self.assertIn("port", stderr.lower())
                spawn.assert_not_called()

    def test_docker_unavailable_refuses_before_starting_containers(self):
        fake = FakeSubprocess(docker_fail=True)
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port())]
        code, stdout, stderr, spawn, _ = self.invoke(argv, fake, patch_watchdog=False)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("Docker daemon or Compose CLI is unavailable", stderr)
        self.assertTrue(all(command[1:2] == ["info"] for command, _ in fake.calls))
        spawn.assert_not_called()

    def test_invalid_ttl_refused_before_subprocess(self):
        for ttl in (0, 241):
            with self.subTest(ttl=ttl):
                fake = FakeSubprocess()
                code, stdout, stderr, spawn, _ = self.invoke(
                    ["--yes", "--project-name", self.PROJECT, "--port",
                     str(smoke.choose_free_port()), "--ttl-minutes", str(ttl)],
                    fake, patch_watchdog=False,
                )
                self.assertEqual(code, smoke.EXIT_USAGE)
                self.assertEqual(fake.calls, [])
                self.assertIn("TTL", stderr)
                spawn.assert_not_called()

    def test_existing_project_resources_refused_before_up(self):
        fake = FakeSubprocess(existing=True)
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port())]
        code, stdout, stderr, spawn, _ = self.invoke(argv, fake, patch_watchdog=False)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("existing resources", stderr)
        commands = [command for command, _ in fake.calls]
        self.assertFalse(any("up" in command for command in commands))
        self.assertFalse(any("down" in command for command in commands))
        spawn.assert_not_called()

    def test_full_mocked_run_prints_safe_summary_and_cleans_up_only_its_project(self):
        fake = FakeSubprocess(inject_secret=True)
        watchdog = FakeWatchdog()
        port = smoke.choose_free_port()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-{secrets.token_hex(4)}.json"
        )
        argv = [
            "--yes", "--project-name", self.PROJECT, "--port", str(port),
            "--evidence", str(evidence),
        ]
        with patch.dict(os.environ, {
            "COMPOSE_PROJECT_NAME": "mjobs-micro",
            "COMPOSE_FILE": "foreign.yml",
            "COMPOSE_ENV_FILES": "foreign.env",
            "POSTGRES_PASSWORD": "inherited-live-password-sentinel",
        }):
            code, stdout, stderr, spawn, _ = self.invoke(argv, fake, watchdog)

        self.assertEqual(code, smoke.EXIT_OK, stderr)
        self.assertIsNotNone(fake.up_env)
        up_env = fake.up_env
        self.assertEqual(up_env["COMPOSE_PROJECT_NAME"], self.PROJECT)
        self.assertEqual(up_env["COMPOSE_PROFILES"], "fixture")
        self.assertEqual(up_env["MJOBS_OPERATION_MODE"], "FIXTURE")
        self.assertEqual(up_env["MJOBS_COMPOSE_MOCK"], "1")
        self.assertEqual(up_env["MJOBS_PORT"], str(port))
        self.assertEqual(up_env["MJOBS_IMAGE"], smoke.DISPOSABLE_IMAGE)
        self.assertNotIn("COMPOSE_FILE", up_env)
        self.assertNotIn("COMPOSE_ENV_FILES", up_env)
        self.assertNotIn(up_env["POSTGRES_PASSWORD"], ("", "inherited-live-password-sentinel"))
        self.assertRegex(up_env["MJOBS_DEV_GUARD_TOKEN"], r"^[0-9a-f]{32}$")
        self.assertTrue(up_env["MJOBS_CREDENTIAL_ENCRYPTION_KEY"])

        commands = [command for command, _ in fake.calls]
        up = next(command for command in commands if "up" in command and command[0] == "docker")
        self.assertIn("compose.yml", " ".join(up))
        self.assertIn("compose.dev-fixture.yml", " ".join(up))
        self.assertIn("--project-name", up)
        self.assertEqual(up[up.index("--project-name") + 1], self.PROJECT)
        self.assertIn("--profile", up)
        self.assertIn("fixture", up)
        self.assertIn("--build", up)
        self.assertIn("--detach", up)
        self.assertIn("--wait", up)
        self.assertIn("--wait-timeout", up)

        e2e = next(command for command in commands if command[0] != "docker")
        self.assertEqual(
            e2e[:6],
            [smoke.sys.executable, "-m", "cli.mock_e2e", "--api",
             f"http://127.0.0.1:{port}", "--evidence"],
        )
        staged = Path(e2e[6])
        self.assertEqual(staged.parent, evidence.parent)
        self.assertNotEqual(staged, evidence)
        self.assertTrue(staged.name.startswith(evidence.name + ".partial-"))

        down = next(command for command in commands if "down" in command)
        self.assertEqual(down[0], "docker")
        self.assertEqual(down[1], "compose")
        self.assertEqual(down[down.index("--project-name") + 1], self.PROJECT)
        self.assertIn("--profile", down)
        self.assertIn("fixture", down)
        self.assertIn("--remove-orphans", down)
        self.assertIn("--volumes", down)
        self.assertFalse(any("prune" in command for command in commands))
        self.assertEqual(
            [command for command in commands if "down" in command],
            [down],
        )

        spawn.assert_called_once()
        spawn_project, spawn_token, spawn_expiry = spawn.call_args.args
        self.assertEqual(spawn_project, self.PROJECT)
        self.assertEqual(spawn_token, up_env["MJOBS_DEV_GUARD_TOKEN"])
        self.assertEqual(str(spawn_expiry), up_env["MJOBS_DEV_GUARD_EXPIRES"])
        self.assertTrue(watchdog.terminated)

        combined = stdout + stderr
        self.assertIn(self.PROJECT, stdout)
        self.assertIn(str(port), stdout)
        self.assertIn(smoke.display_path(evidence), stdout)
        self.assertIn("runtime=", stdout)
        self.assertIn("Compose smoke PASS", stdout)
        self.assertIn("Disposed disposable Compose project", stdout)
        for secret in (up_env["POSTGRES_PASSWORD"],
                       up_env["MJOBS_CREDENTIAL_ENCRYPTION_KEY"],
                       up_env["MJOBS_DEV_GUARD_TOKEN"],
                       "inherited-live-password-sentinel"):
            self.assertNotIn(secret, combined)
        self.assertIn("[redacted]", combined)

    def test_e2e_failure_still_cleans_up_and_reports_runtime(self):
        fake = FakeSubprocess(e2e_returncode=1, inject_secret=True)
        watchdog = FakeWatchdog()
        port = smoke.choose_free_port()
        argv = [
            "--yes", "--project-name", self.PROJECT, "--port", str(port),
            "--evidence", str(smoke.ROOT / "outputs" / "test-tmp" /
                              f"compose-smoke-fail-{secrets.token_hex(4)}.json"),
        ]
        code, stdout, stderr, spawn, _ = self.invoke(argv, fake, watchdog)
        self.assertEqual(code, smoke.EXIT_FAILED)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any("down" in command for command in commands))
        self.assertIn("Mock end-to-end step failed with exit status 1", stderr)
        self.assertIn("runtime", stderr)
        self.assertTrue(watchdog.terminated)
        self.assertNotIn(fake.up_env["POSTGRES_PASSWORD"], stdout + stderr)
        self.assertNotIn(fake.up_env["MJOBS_CREDENTIAL_ENCRYPTION_KEY"], stdout + stderr)

    def test_up_failure_without_resources_does_not_require_down(self):
        fake = FakeSubprocess(up_returncode=2)
        watchdog = FakeWatchdog()
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port())]
        code, stdout, stderr, spawn, _ = self.invoke(argv, fake, watchdog)
        self.assertEqual(code, smoke.EXIT_FAILED)
        commands = [command for command, _ in fake.calls]
        self.assertFalse(any("down" in command for command in commands))
        self.assertIn("Docker command failed (2)", stderr)
        self.assertTrue(watchdog.terminated)

    def test_up_failure_cleans_only_failed_start_leftovers_via_guard(self):
        fake = FakeSubprocess(up_returncode=1)
        watchdog = FakeWatchdog()
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port())]
        with patch.object(guard, "cleanup") as cleanup:
            code, stdout, stderr, spawn, _ = self.invoke(argv, fake, watchdog)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIsInstance(cleanup.call_args.kwargs["failed_start_since"], float)
        self.assertNotIn("MANUAL_REVIEW_REQUIRED", stderr)
        self.assertTrue(watchdog.terminated)

    def test_successful_up_never_uses_failed_start_cleanup(self):
        fake = FakeSubprocess()
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port()),
                "--evidence", str(smoke.ROOT / "outputs" / "test-tmp" /
                                  f"compose-smoke-ok-{secrets.token_hex(4)}.json")]
        with patch.object(guard, "cleanup") as cleanup:
            self.invoke(argv, fake, FakeWatchdog())
        self.assertIsNone(cleanup.call_args.kwargs["failed_start_since"])

    def test_failed_start_leftovers_that_cannot_be_proven_stay_manual_review(self):
        fake = FakeSubprocess(up_returncode=1)
        watchdog = FakeWatchdog()
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port())]
        with patch.object(guard, "cleanup", side_effect=RuntimeError(
                "Refusing failed-start cleanup: resource ownership mismatch")):
            code, stdout, stderr, spawn, _ = self.invoke(argv, fake, watchdog)
        self.assertEqual(code, smoke.EXIT_MANUAL_REVIEW)
        self.assertIn("MANUAL_REVIEW_REQUIRED", stderr)
        self.assertFalse(watchdog.terminated)

    def test_cleanup_ownership_mismatch_fails_closed_without_down(self):
        fake = FakeSubprocess(cleanup_token="f" * 32)
        watchdog = FakeWatchdog()
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port())]
        code, stdout, stderr, spawn, _ = self.invoke(argv, fake, watchdog)
        self.assertEqual(code, smoke.EXIT_MANUAL_REVIEW)
        commands = [command for command, _ in fake.calls]
        self.assertFalse(any("down" in command for command in commands))
        self.assertIn("MANUAL_REVIEW_REQUIRED", stderr)
        self.assertIn(self.PROJECT, stderr)
        self.assertFalse(watchdog.terminated)

    def test_no_build_option_is_forwarded(self):
        fake = FakeSubprocess()
        argv = ["--yes", "--project-name", self.PROJECT, "--port",
                str(smoke.choose_free_port()), "--no-build"]
        code, stdout, stderr, spawn, _ = self.invoke(argv, fake, FakeWatchdog())
        self.assertEqual(code, smoke.EXIT_OK, stderr)
        up = next(command for command, _ in fake.calls if "up" in command)
        self.assertIn("--no-build", up)
        self.assertNotIn("--build", up)

    def test_keyboard_interrupt_returns_130_after_cleanup_attempt(self):
        fake = FakeSubprocess(interrupt_on_e2e=True)
        watchdog = FakeWatchdog()
        argv = [
            "--yes", "--project-name", self.PROJECT, "--port",
            str(smoke.choose_free_port()),
        ]
        code, stdout, stderr, _spawn, _ = self.invoke(argv, fake, watchdog)
        self.assertEqual(code, 130)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any(command[0] == "docker" and "down" in command for command in commands))
        self.assertIn("Interrupted", stderr)
        self.assertTrue(watchdog.terminated)

    def test_watchdog_token_is_passed_only_in_argv_not_environment(self):
        project = self.PROJECT
        token = "abc"
        expiry = 1234567890
        seen = {}

        class FakeProcess:
            def poll(self):
                return None

        def fake_popen(command, **kwargs):
            seen["command"] = list(command)
            seen["kwargs"] = dict(kwargs)
            return FakeProcess()

        temp_root = smoke.ROOT / "outputs" / "test-tmp" / (
            f"watchdog-{secrets.token_hex(4)}"
        )
        try:
            with patch.object(guard, "ROOT", temp_root), \
                    patch("subprocess.Popen", side_effect=fake_popen):
                smoke._spawn_watchdog(project, token, expiry)
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
        self.assertEqual(
            seen["command"],
            [
                sys.executable,
                "-m",
                "tools.dev_fixture_guard",
                "watchdog",
                project,
                token,
                str(expiry),
            ],
        )
        self.assertNotIn("env", seen["kwargs"])
        self.assertNotIn(token, seen["kwargs"].get("env", {}).values())

    def test_docs_match_exit_130_and_watchdog_token_argv_behavior(self):
        doc = (smoke.ROOT / "docs" / "dev" / "COMPOSE_SMOKE.md").read_text("utf-8")
        self.assertIn("`130` interrupted", doc)
        self.assertIn("KeyboardInterrupt", doc)
        self.assertIn("argv only, not in its environment", doc)
        self.assertNotIn("as well as its", doc)

    def test_missing_e2e_evidence_cannot_pass(self):
        fake = FakeSubprocess(write_evidence=False)
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-missing-{secrets.token_hex(4)}.json"
        )
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog, patch_restart=False,
            )
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("evidence", stderr.lower())
        self.assertNotIn("Compose smoke PASS", stdout)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any(command[0] == "docker" and "down" in command
                            for command in commands))
        self.assertTrue(watchdog.terminated)

    def test_invalid_e2e_evidence_cannot_pass(self):
        base = valid_evidence()
        mutations = {
            "failed result": lambda row: row.update(result="FAIL"),
            "duplicate submission count": lambda row: row["confirmation"].update(
                submission_count=2),
            "external enabled": lambda row: row.update(
                external_submission_enabled=True),
            "missing documents": lambda row: row.update(documents=[]),
            "missing application": lambda row: row.pop("application_id"),
            "wrong confirmation owner": lambda row: row["confirmation"].update(
                application_id="f" * 64),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                payload = json.loads(json.dumps(base))
                mutate(payload)
                fake = FakeSubprocess(evidence_payload=payload)
                evidence = smoke.ROOT / "outputs" / "test-tmp" / (
                    f"compose-smoke-invalid-{secrets.token_hex(4)}.json"
                )
                try:
                    code, stdout, stderr, _spawn, _ = self.invoke(
                        ["--yes", "--project-name", self.PROJECT,
                         "--port", str(smoke.choose_free_port()),
                         "--evidence", str(evidence)],
                        fake, FakeWatchdog(), patch_restart=False,
                    )
                finally:
                    evidence.unlink(missing_ok=True)
                self.assertEqual(code, smoke.EXIT_FAILED)
                self.assertIn("evidence", stderr.lower())
                self.assertNotIn("Compose smoke PASS", stdout)

    def test_stale_unchanged_evidence_cannot_pass_without_a_fresh_write(self):
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-stale-{secrets.token_hex(4)}.json"
        )
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(valid_evidence()), encoding="utf-8")
        fake = FakeSubprocess(write_evidence=False)
        watchdog = FakeWatchdog()
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog, patch_restart=False,
            )
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("fresh", stderr.lower())
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertTrue(watchdog.terminated)

    def test_oversized_e2e_evidence_is_refused_before_reading(self):
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-oversized-{secrets.token_hex(4)}.json"
        )
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_bytes(b"x" * (smoke.MAX_EVIDENCE_BYTES + 1))
        try:
            with patch.object(
                    Path, "read_bytes",
                    side_effect=AssertionError("oversized evidence must not be read")):
                with self.assertRaises(smoke.SmokeFailure) as raised:
                    smoke.load_mock_evidence(evidence)
            self.assertIn("too large", str(raised.exception).lower())
        finally:
            evidence.unlink(missing_ok=True)

    def test_directory_evidence_path_is_refused_before_docker(self):
        directory = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-dir-{secrets.token_hex(4)}"
        )
        directory.mkdir(parents=True, exist_ok=False)
        try:
            fake = FakeSubprocess()
            code, stdout, stderr, spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(directory)],
                fake, patch_watchdog=False, patch_restart=False,
            )
        finally:
            directory.rmdir()
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("regular file", stderr.lower())
        self.assertEqual(fake.calls, [])
        spawn.assert_not_called()
        self.assertNotIn("Compose smoke PASS", stdout)

    def test_symlink_evidence_path_is_refused_before_docker(self):
        temp = smoke.ROOT / "outputs" / "test-tmp"
        temp.mkdir(parents=True, exist_ok=True)
        target = temp / f"compose-smoke-target-{secrets.token_hex(4)}.json"
        link = temp / f"compose-smoke-link-{secrets.token_hex(4)}.json"
        target.write_text(json.dumps(valid_evidence()), encoding="utf-8")
        try:
            try:
                os.symlink(target, link)
            except (OSError, NotImplementedError):
                self.skipTest("Symlink creation is unavailable in this environment")
            fake = FakeSubprocess()
            code, stdout, stderr, spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(link)],
                fake, patch_watchdog=False, patch_restart=False,
            )
        finally:
            link.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("regular file", stderr.lower())
        self.assertEqual(fake.calls, [])
        spawn.assert_not_called()
        self.assertNotIn("Compose smoke PASS", stdout)

    def test_successful_run_restarts_services_and_records_readback(self):
        fake = FakeSubprocess()
        watchdog = FakeWatchdog()
        port = smoke.choose_free_port()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-restart-{secrets.token_hex(4)}.json"
        )
        ready_payload = {
            "status": "ready", "db_backend": "postgresql",
            "checks": {
                "configuration": True, "database": True, "schema": True,
                "queue": True, "worker": True, "scheduler": True, "mock": True,
                "workers": {
                    "mjobs-ai": True, "mjobs-application": True,
                    "mjobs-company-discovery": True, "mjobs-discovery": True,
                    "mjobs-document": True,
                },
            },
        }
        try:
            with patch.object(smoke, "wait_for_restart_ready",
                              return_value=ready_payload) as wait_ready, \
                    patch.object(smoke, "verify_restart_readback",
                                 return_value={"result": "PASS", "state": "CONFIRMED",
                                               "provider_receipt_verified": True}) as readback:
                code, stdout, stderr, _spawn, _ = self.invoke(
                    ["--yes", "--project-name", self.PROJECT,
                     "--port", str(port), "--evidence", str(evidence)],
                    fake, watchdog, patch_restart=False,
                )
            self.assertEqual(code, smoke.EXIT_OK, stderr)
            commands = [command for command, _ in fake.calls]
            restart = next(command for command in commands if "restart" in command)
            self.assertEqual(restart[0], "docker")
            self.assertEqual(restart[restart.index("--project-name") + 1], self.PROJECT)
            for service in smoke.RESTART_SERVICES:
                self.assertIn(service, restart)
            wait_ready.assert_called_once()
            self.assertEqual(wait_ready.call_args.args[0], port)
            readback.assert_called_once()
            request, readback_evidence = readback.call_args.args
            request_id = readback.call_args.kwargs["request_id"]
            self.assertTrue(callable(request))
            self.assertEqual(readback_evidence["application_id"],
                             valid_evidence()["application_id"])
            self.assertRegex(request_id, r"^compose-smoke-readback-[0-9a-f]{8}$")
            written = json.loads(evidence.read_text(encoding="utf-8"))
            self.assertEqual(written["restart_readback"]["result"], "PASS")
            self.assertEqual(written["restart_readback"]["state"], "CONFIRMED")
            self.assertEqual(
                written["restart_readback"]["readiness"]["checks"],
                ready_payload["checks"],
            )
            for service in ("worker", "mock"):
                self.assertTrue(
                    written["restart_readback"]["service_runtime"][service]
                    ["runtime_identity_changed"]
                )
                self.assertEqual(
                    written["restart_readback"]["service_runtime"][service]["health"],
                    "healthy",
                )
            self.assertIn("Restart readback PASS", stdout)
        finally:
            evidence.unlink(missing_ok=True)

    def test_restart_failure_fails_smoke_and_cleans_up(self):
        fake = FakeSubprocess(restart_returncode=1)
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-restart-fail-{secrets.token_hex(4)}.json"
        )
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog, patch_restart=False,
            )
            final_exists = evidence.exists()
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertFalse(final_exists)
        self.assertTrue(watchdog.terminated)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any(command[0] == "docker" and "down" in command
                            for command in commands))
        self.assertIn("restart", stderr.lower())

    def test_stale_pre_restart_browser_worker_observation_fails_smoke(self):
        fake = FakeSubprocess(stale_restart_services=("worker",))
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-stale-worker-{secrets.token_hex(4)}.json"
        )
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog,
            )
            final_exists = evidence.exists()
            partial_files = list(
                evidence.parent.glob(evidence.name + ".partial-*")
            )
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertIn("worker runtime identity unchanged", stderr)
        self.assertFalse(final_exists)
        self.assertEqual(partial_files, [])
        self.assertTrue(watchdog.terminated)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any("down" in command for command in commands))

    def test_unhealthy_restarted_mock_observation_fails_smoke(self):
        fake = FakeSubprocess(unhealthy_restart_services=("mock",))
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-unhealthy-mock-{secrets.token_hex(4)}.json"
        )
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog,
            )
            final_exists = evidence.exists()
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertIn("mock health unhealthy", stderr)
        self.assertFalse(final_exists)
        self.assertTrue(watchdog.terminated)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any("down" in command for command in commands))

    def test_partially_stopped_restart_fails_closed(self):
        fake = FakeSubprocess(stopped_restart_services=("document-worker",))
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-partial-{secrets.token_hex(4)}.json"
        )
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog,
            )
            final_exists = evidence.exists()
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertIn("document-worker state exited", stderr)
        self.assertFalse(final_exists)
        self.assertTrue(watchdog.terminated)

    def test_interrupted_restart_does_not_publish_pre_restart_evidence(self):
        fake = FakeSubprocess(interrupt_on_restart=True)
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-interrupted-restart-{secrets.token_hex(4)}.json"
        )
        try:
            code, stdout, stderr, _spawn, _ = self.invoke(
                ["--yes", "--project-name", self.PROJECT,
                 "--port", str(smoke.choose_free_port()),
                 "--evidence", str(evidence)],
                fake, watchdog, patch_restart=False,
            )
            final_exists = evidence.exists()
            partial_files = list(
                evidence.parent.glob(evidence.name + ".partial-*")
            )
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, 130)
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertIn("Interrupted", stderr)
        self.assertFalse(final_exists)
        self.assertEqual(partial_files, [])
        self.assertTrue(watchdog.terminated)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any("down" in command for command in commands))

    def test_readback_failure_fails_smoke_and_cleans_up(self):
        fake = FakeSubprocess()
        watchdog = FakeWatchdog()
        evidence = smoke.ROOT / "outputs" / "test-tmp" / (
            f"compose-smoke-readback-fail-{secrets.token_hex(4)}.json"
        )
        try:
            with patch.object(smoke, "wait_for_restart_ready",
                              return_value={"status": "ready"}), \
                    patch.object(smoke, "verify_restart_readback",
                                 side_effect=smoke.SmokeFailure("readback mismatch")):
                code, stdout, stderr, _spawn, _ = self.invoke(
                    ["--yes", "--project-name", self.PROJECT,
                     "--port", str(smoke.choose_free_port()),
                     "--evidence", str(evidence)],
                    fake, watchdog, patch_restart=False,
                )
        finally:
            evidence.unlink(missing_ok=True)
        self.assertEqual(code, smoke.EXIT_FAILED)
        self.assertIn("readback mismatch", stderr)
        self.assertNotIn("Compose smoke PASS", stdout)
        self.assertTrue(watchdog.terminated)
        commands = [command for command, _ in fake.calls]
        self.assertTrue(any(command[0] == "docker" and "down" in command
                            for command in commands))


class ComposeSmokeReadbackTests(unittest.TestCase):
    def responses(self, evidence):
        application_id = evidence["application_id"]
        profile_id = evidence["profile_id"]
        application_path = (
            f"/profiles/{profile_id}/applications/{application_id}"
        )
        documents = []
        for row in evidence["documents"]:
            documents.append({
                **json.loads(json.dumps(row)),
                "application_id": application_id,
                "profile_id": profile_id,
            })
        return {
            ("GET", "/health"): {
                "status": "ok", "check": "liveness", "mode": "LOCAL_FIRST",
                "operation_mode": "FIXTURE",
                "external_submission_enabled": False,
            },
            ("GET", "/settings"): {
                "operation_mode": "FIXTURE", "mode": "LOCAL_FIRST",
                "external_submission_enabled": False,
            },
            ("GET", f"/profiles/{profile_id}"): {
                "id": profile_id, "name": "Alex Fixture",
                "email": "alex@example.test",
            },
            ("GET", f"/jobs?profile_id={profile_id}"): {
                "jobs": [
                    {"id": "1" * 64, "requisition": "A"},
                    {"id": "2" * 64, "requisition": "B"},
                ],
            },
            ("GET", application_path): {
                "id": application_id, "profile_id": profile_id,
                "state": "CONFIRMED",
                "confirmation": evidence["confirmation"],
            },
            ("GET", "/operations/" + evidence["operation_id"]): {
                "id": evidence["operation_id"], "kind": "APPLY_MOCK",
                "state": "COMPLETED",
            },
            ("GET", application_path + "/documents"): {
                "documents": documents,
            },
            ("POST", application_path + "/mock-run"): {
                "operation_id": evidence["operation_id"], "state": "COMPLETED",
            },
            ("POST", application_path + "/confirmation-check"): {
                "status": "CONFIRMED", "application_state": "CONFIRMED",
                "provider_receipt_verified": True,
                "confirmation": {
                    "reference_number": evidence["confirmation"]["reference_number"],
                    "timestamp": evidence["confirmation"]["timestamp"],
                },
            },
        }

    def fake_request(self, rows):
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            key = (method, path)
            if key not in rows:
                raise AssertionError(f"unexpected readback request: {key}")
            value = rows[key]
            if callable(value):
                value = value(payload)
            return json.loads(json.dumps(value))

        request.calls = calls
        return request

    def test_restart_readback_accepts_the_matching_persisted_mock_flow(self):
        evidence = valid_evidence()
        rows = self.responses(evidence)
        application_path = (
            f"/profiles/{evidence['profile_id']}/applications/"
            f"{evidence['application_id']}"
        )
        sequence = iter([
            {
                "id": evidence["application_id"],
                "profile_id": evidence["profile_id"],
                "state": "CONFIRMED",
                "confirmation": evidence["confirmation"],
            },
            {
                "id": evidence["application_id"],
                "profile_id": evidence["profile_id"],
                "state": "CONFIRMED",
                "confirmation": evidence["confirmation"],
            },
        ])
        rows[("GET", application_path)] = lambda _payload: next(sequence)
        request = self.fake_request(rows)
        result = smoke.verify_restart_readback(
            request, evidence, request_id="compose-smoke-readback-0123abcd",
        )
        self.assertEqual(result["result"], "PASS")
        self.assertEqual(result["state"], "CONFIRMED")
        self.assertEqual(result["submission_count"], 1)
        self.assertEqual(result["provider_receipt_verified"], True)
        self.assertEqual(result["duplicate_operation_id"], evidence["operation_id"])
        self.assertEqual(
            sorted(result["documents"], key=lambda row: row["kind"]),
            sorted(
                [{"id": row["id"], "kind": row["kind"], "sha256": row["sha256"]}
                 for row in evidence["documents"]],
                key=lambda row: row["kind"],
            ),
        )
        self.assertIn(
            ("POST", application_path + "/confirmation-check",
             {"request_id": "compose-smoke-readback-0123abcd"}),
            request.calls,
        )

    def test_restart_readback_rejects_changed_persisted_state(self):
        base = valid_evidence()
        cases = {
            "changed application state": lambda rows, evidence, path: rows[
                ("GET", path)].update(state="PREPARED"),
            "changed confirmation": lambda rows, evidence, path: rows[
                ("GET", path)]["confirmation"].update(submission_count=2),
            "changed duplicate operation": lambda rows, evidence, path: rows[
                ("POST", path + "/mock-run")].update(operation_id="f" * 64),
            "changed job inventory": lambda rows, evidence, path: rows[
                ("GET", f"/jobs?profile_id={evidence['profile_id']}")].update(
                    jobs=[]),
            "unverified receipt": lambda rows, evidence, path: rows[
                ("POST", path + "/confirmation-check")].update(
                    provider_receipt_verified=False),
            "changed document digest": lambda rows, evidence, path: rows[
                ("GET", path + "/documents")]["documents"][0]["sha256"].update(
                    pdf="0" * 64),
            "external submission enabled": lambda rows, evidence, path: rows[
                ("GET", "/settings")].update(external_submission_enabled=True),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                evidence = json.loads(json.dumps(base))
                rows = self.responses(evidence)
                application_path = (
                    f"/profiles/{evidence['profile_id']}/applications/"
                    f"{evidence['application_id']}"
                )
                mutate(rows, evidence, application_path)
                request = self.fake_request(rows)
                with self.assertRaises(smoke.SmokeFailure):
                    smoke.verify_restart_readback(
                        request, evidence,
                        request_id="compose-smoke-readback-0123abcd",
                    )

    def test_restart_readiness_requires_browser_worker_scheduler_and_mock_checks(self):
        ready = {
            "status": "ready",
            "db_backend": "postgresql",
            "checks": {
                "configuration": True, "database": True, "schema": True,
                "queue": True, "worker": True, "scheduler": True, "mock": True,
                "workers": {
                    "mjobs-ai": True, "mjobs-application": True,
                    "mjobs-company-discovery": True, "mjobs-discovery": True,
                    "mjobs-document": True,
                },
            },
        }
        self.assertIs(smoke.validate_restart_readiness(ready), ready)
        cases = {
            "wrong status": lambda row: row.update(status="degraded"),
            "missing checks": lambda row: row.pop("checks"),
            "worker false": lambda row: row["checks"].update(worker=False),
            "mock false": lambda row: row["checks"].update(mock=False),
            "scheduler false": lambda row: row["checks"].update(scheduler=False),
            "browser worker queue stale": lambda row: row["checks"]["workers"].update(
                {"mjobs-application": False}
            ),
            "missing required queue": lambda row: row["checks"]["workers"].pop(
                "mjobs-document"
            ),
            "empty workers": lambda row: row["checks"].update(workers={}),
            "missing schema": lambda row: row["checks"].pop("schema"),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                payload = json.loads(json.dumps(ready))
                mutate(payload)
                with self.assertRaises(smoke.SmokeFailure):
                    smoke.validate_restart_readiness(payload)


if __name__ == "__main__":
    unittest.main()
