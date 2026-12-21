"""No-Docker safety tests for the local disposable Compose smoke runner."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import unittest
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
                 interrupt_on_e2e=False):
        self.calls = []
        self.docker_fail = docker_fail
        self.existing = existing
        self.e2e_returncode = e2e_returncode
        self.cleanup_token = cleanup_token
        self.up_returncode = up_returncode
        self.inject_secret = inject_secret
        self.interrupt_on_e2e = interrupt_on_e2e
        self.up_done = False
        self.up_succeeded = False
        self.up_env = None

    def completed(self, command, returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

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
            if args[:1] == ["inspect"]:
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
        return self.completed(command, self.e2e_returncode, stdout, stderr)


class ComposeSmokeSafetyTests(unittest.TestCase):
    PROJECT = "mjobs-fixture-012345abcdef"

    def invoke(self, argv, fake, watchdog=None, patch_watchdog=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        watchdog = watchdog or FakeWatchdog()
        with patch("subprocess.run", side_effect=fake), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            if patch_watchdog:
                with patch.object(smoke, "_spawn_watchdog", return_value=watchdog) as spawn:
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
            e2e,
            [smoke.sys.executable, "-m", "cli.mock_e2e", "--api",
             f"http://127.0.0.1:{port}", "--evidence", str(evidence)],
        )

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


if __name__ == "__main__":
    unittest.main()
