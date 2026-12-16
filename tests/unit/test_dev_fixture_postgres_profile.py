"""No-Docker tests for the PostgreSQL-only disposable fixture profile.

Every Docker interaction is served by an in-memory fake that rejects any
command outside the expected set, so these tests never start or remove a
real container.
"""
import hashlib
import json
import os
import re
from unittest import TestCase
from unittest.mock import Mock, patch

from tools import dev_fixture_guard as guard


class FakePostgresDocker:
    IMAGE_ID = "sha256:" + "d" * 64

    def __init__(self, *, ready_after=1, port_lines=("127.0.0.1:55555",),
                 rm_error=None, rm_noop=False, image_present=True):
        self.containers = {}
        self.calls = []
        self.ready_after = ready_after
        self.probes = 0
        self.port_lines = list(port_lines)
        self.rm_error = rm_error
        self.rm_noop = rm_noop
        self.image_present = image_present
        self.removed = []

    def add(self, name, token, expiry, *, status="exited", project_label=None):
        cid = hashlib.sha256(f"{name}{token}".encode()).hexdigest()
        labels = {guard.TOKEN_LABEL: token, guard.EXPIRY_LABEL: str(expiry),
                  guard.POSTGRES_PROFILE_LABEL: guard.POSTGRES_PROFILE}
        self.containers[cid] = {
            "Id": cid, "Name": f"/{name}", "Image": self.IMAGE_ID,
            "Config": {"Labels": labels}, "Mounts": [], "State": {"Status": status},
        }
        return cid

    def __call__(self, *args, env=None, timeout=90):
        self.calls.append((args, env))
        head = args[0]
        if args[:2] == ("image", "inspect"):
            if not self.image_present:
                raise RuntimeError("Docker command failed (1); stderr omitted")
            return self.IMAGE_ID
        if head == "create":
            name = args[args.index("--name") + 1]
            labels = {}
            for index, value in enumerate(args):
                if value == "--label":
                    key, _, label_value = args[index + 1].partition("=")
                    labels[key] = label_value
            cid = hashlib.sha256(name.encode()).hexdigest()
            self.containers[cid] = {
                "Id": cid, "Name": f"/{name}", "Image": self.IMAGE_ID,
                "Config": {"Labels": labels}, "Mounts": [],
                "State": {"Status": "created"},
            }
            return cid
        if head == "start":
            self.containers[args[1]]["State"]["Status"] = "running"
            return ""
        if head == "exec":
            self.probes += 1
            if self.probes < self.ready_after:
                raise RuntimeError("Docker command failed (1); stderr omitted")
            return "1"
        if head == "port":
            return "\n".join(self.port_lines)
        if head == "ps":
            if f"label={guard.POSTGRES_PROFILE_LABEL}=postgres" not in args:
                raise AssertionError("PostgreSQL inventory must filter by profile label")
            return "\n".join(self.containers)
        if head == "inspect":
            return "\n".join(json.dumps(self.containers[cid]) for cid in args[3:])
        if head == "rm":
            if self.rm_error is not None:
                raise self.rm_error
            if not self.rm_noop:
                for cid in [value for value in args[1:] if not value.startswith("--")]:
                    self.containers.pop(cid)
                    self.removed.append(cid)
            return ""
        if args[:1] == ("volume",):
            return ""
        raise AssertionError(f"unexpected docker command: {args}")

    def commands(self):
        return [args for args, _ in self.calls]


class PostgresProfileTests(TestCase):
    PROJECT = "mjobs-fixture-012345abcdef"
    TOKEN = "b" * 32
    EXPIRY = 4102444800  # far future, 2100-01-01

    def run_profile(self, fake, *, child_returncode=0, watchdog=None, extra=()):
        watchdog = watchdog or Mock(poll=Mock(return_value=None))
        child = Mock(returncode=child_returncode)
        with patch.object(guard, "docker", side_effect=fake), \
                patch.object(guard, "spawn_watchdog", return_value=watchdog) as spawn, \
                patch.object(guard.subprocess, "run", return_value=child) as run_child, \
                patch.object(guard.time, "sleep"):
            code = guard.main(["run", "--profile", "postgres", *extra,
                               "--", "python", "-c", "pass"])
        return code, watchdog, spawn, run_child

    def test_full_flow_exports_dsn_only_to_child_and_removes_exact_id(self):
        fake = FakePostgresDocker()
        code, watchdog, spawn, run_child = self.run_profile(fake, child_returncode=0)
        self.assertEqual(code, 0)
        spawn.assert_called_once()
        self.assertTrue(spawn.call_args.kwargs["postgres"])
        child_env = run_child.call_args.kwargs["env"]
        dsn = child_env["MJOBS_TEST_POSTGRES_URL"]
        self.assertEqual(dsn, child_env["MJOBS_57_DISPOSABLE_POSTGRES_URL"])
        match = re.fullmatch(
            r"postgresql\+psycopg://mjobs:([A-Za-z0-9_-]+)@127\.0\.0\.1:55555/mjobs_test", dsn)
        self.assertIsNotNone(match)
        password = match.group(1)
        # The password reaches Docker only through the client environment, never argv.
        for args in fake.commands():
            self.assertNotIn(password, " ".join(args))
        self.assertNotIn(password, " ".join(run_child.call_args.args[0]))
        create_env = next(env for args, env in fake.calls if args[0] == "create")
        self.assertEqual(create_env["POSTGRES_PASSWORD"], password)
        create_args = next(args for args, _ in fake.calls if args[0] == "create")
        self.assertIn("-e", create_args)
        self.assertIn("POSTGRES_PASSWORD", create_args)
        self.assertNotIn(f"POSTGRES_PASSWORD={password}", create_args)
        self.assertEqual(len(fake.removed), 1)
        self.assertEqual(fake.containers, {})
        watchdog.terminate.assert_called_once()

    def test_create_arguments_enforce_isolation_limits_and_labels(self):
        args = guard.postgres_create_arguments(self.PROJECT, self.TOKEN, self.EXPIRY,
                                               "sha256:" + "e" * 64)
        self.assertEqual(args[0], "create")
        self.assertEqual(args[args.index("--restart") + 1], "no")
        self.assertEqual(args[args.index("--pull") + 1], "never")
        self.assertEqual(args[args.index("--memory") + 1], "512m")
        self.assertEqual(args[args.index("--cpus") + 1], "1")
        self.assertEqual(args[args.index("--publish") + 1], "127.0.0.1::5432")
        self.assertIn(f"{guard.TOKEN_LABEL}={self.TOKEN}", args)
        self.assertIn(f"{guard.EXPIRY_LABEL}={self.EXPIRY}", args)
        self.assertIn(f"{guard.POSTGRES_PROFILE_LABEL}=postgres", args)
        self.assertIn("POSTGRES_DB=mjobs_test", args)
        self.assertEqual(args[-1], "sha256:" + "e" * 64)
        for forbidden in ("-v", "--volume", "--mount", "--network", "--rm", "--privileged"):
            self.assertNotIn(forbidden, args)
        self.assertNotIn("--restart=always", args)

    def test_child_environment_strips_inherited_endpoints_and_sets_dsn(self):
        source = {"PGHOST": "db.example", "PGPORT": "5433", "PGPASSWORD": "x",
                  "MJOBS_DATABASE_URL": "postgresql://production", "KEEP": "1",
                  "MJOBS_TEST_POSTGRES_URL": "postgresql://other"}
        dsn = "postgresql+psycopg://mjobs:pw@127.0.0.1:55555/mjobs_test"
        env = guard.postgres_child_environment(source, dsn)
        for key in ("PGHOST", "PGPORT", "PGPASSWORD", "MJOBS_DATABASE_URL"):
            self.assertNotIn(key, env)
        self.assertEqual(env["MJOBS_TEST_POSTGRES_URL"], dsn)
        self.assertEqual(env["MJOBS_57_DISPOSABLE_POSTGRES_URL"], dsn)
        self.assertEqual(env["KEEP"], "1")

    def test_host_port_must_be_a_single_loopback_mapping(self):
        with patch.object(guard, "docker", return_value="127.0.0.1:55555"):
            self.assertEqual(guard.postgres_host_port("c" * 64, {}), 55555)
        for output in ("127.0.0.1:55555\n[::1]:55555", "0.0.0.0:55555", "127.0.0.1:80", ""):
            with patch.object(guard, "docker", return_value=output):
                with self.assertRaises(RuntimeError):
                    guard.postgres_host_port("c" * 64, {})

    def test_readiness_requires_tcp_select_and_is_bounded(self):
        fake = FakePostgresDocker(ready_after=3)
        with patch.object(guard, "docker", side_effect=fake), patch.object(guard.time, "sleep"):
            guard.wait_postgres_ready("c" * 64, {})
        self.assertEqual(fake.probes, 3)
        never = FakePostgresDocker(ready_after=10**6)
        with patch.object(guard, "docker", side_effect=never), patch.object(guard.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "did not become ready"):
                guard.wait_postgres_ready("c" * 64, {}, timeout=0)
        probe = never.commands()[0]
        self.assertIn("--host", probe)
        self.assertIn("127.0.0.1", probe)

    def test_missing_local_image_fails_before_any_container_or_watchdog(self):
        fake = FakePostgresDocker(image_present=False)
        with self.assertRaisesRegex(RuntimeError, "not present locally"):
            self.run_profile(fake)
        self.assertFalse(any(args[0] == "create" for args in fake.commands()))

    def test_pinned_image_matches_compose_postgres_service(self):
        self.assertEqual(guard.postgres_pinned_image(), guard.POSTGRES_IMAGE_REF)
        self.assertEqual(guard.POSTGRES_IMAGE_REF, "postgres:17")

    def test_refuses_build_recovery_port_and_out_of_range_ttl(self):
        with self.assertRaisesRegex(ValueError, "accepts only"):
            guard.main(["run", "--profile", "postgres", "--build", "--", "python", "-c", "pass"])
        with self.assertRaisesRegex(ValueError, "accepts only"):
            guard.main(["run", "--profile", "postgres", "--port", "18741",
                        "--", "python", "-c", "pass"])
        with self.assertRaisesRegex(ValueError, "accepts only"):
            guard.main(["run", "--profile", "postgres", "--recovery", "--image-ref",
                        "x:y", "--", "python", "-c", "pass"])
        with self.assertRaises(SystemExit):
            guard.main(["run", "--profile", "postgres", "--ttl-minutes", "241",
                        "--", "python", "-c", "pass"])

    def test_default_ttl_is_sixty_minutes(self):
        with patch.object(guard, "run_postgres", return_value=0) as run_postgres:
            guard.main(["run", "--profile", "postgres", "--", "python", "-c", "pass"])
        self.assertEqual(run_postgres.call_args.args[0].ttl_minutes, 60)
        self.assertEqual(guard.POSTGRES_MAX_TTL_MINUTES, 240)

    def test_running_fixture_budget_blocks_second_container(self):
        fake = FakePostgresDocker()
        fake.add("mjobs-fixture-111111111111", "c" * 32, self.EXPIRY, status="running")
        with self.assertRaisesRegex(RuntimeError, "limit reached"):
            self.run_profile(fake)
        self.assertFalse(any(args[0] == "create" for args in fake.commands()))

    def test_child_failure_still_cleans_up_and_returns_child_status(self):
        fake = FakePostgresDocker()
        code, watchdog, _, _ = self.run_profile(fake, child_returncode=7)
        self.assertEqual(code, 7)
        self.assertEqual(fake.containers, {})
        watchdog.terminate.assert_called_once()

    def test_cleanup_failure_is_never_reported_as_success(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        watchdog = Mock(poll=Mock(return_value=None))
        with self.assertRaisesRegex(RuntimeError, "cleanup was not proven"):
            self.run_profile(fake, watchdog=watchdog)
        watchdog.terminate.assert_not_called()

    def test_cleanup_verification_detects_surviving_container(self):
        fake = FakePostgresDocker(rm_noop=True)
        cid = fake.add(self.PROJECT, self.TOKEN, self.EXPIRY, status="running")
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaisesRegex(RuntimeError, "remains after removal"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN, expected_expiry=self.EXPIRY)
        self.assertIn(cid, fake.containers)

    def test_cleanup_refuses_name_or_label_mismatch_without_removing(self):
        fake = FakePostgresDocker()
        cid = fake.add("someone-else-project-0", self.TOKEN, self.EXPIRY)
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN, expected_expiry=self.EXPIRY)
        self.assertEqual(fake.removed, [])
        self.assertIn(cid, fake.containers)

    def test_cleanup_touches_only_exact_token_owned_container(self):
        fake = FakePostgresDocker()
        owned = fake.add(self.PROJECT, self.TOKEN, self.EXPIRY)
        other = fake.add("mjobs-fixture-222222222222", "c" * 32, self.EXPIRY)
        with patch.object(guard, "docker", side_effect=fake):
            guard.cleanup_postgres(self.PROJECT, self.TOKEN, expected_expiry=self.EXPIRY)
        self.assertEqual(fake.removed, [owned])
        self.assertIn(other, fake.containers)
        self.assertFalse(any("prune" in args for args in fake.commands()))

    def test_sweep_removes_only_expired_tool_owned_containers_when_applied(self):
        fake = FakePostgresDocker()
        expired = fake.add(self.PROJECT, self.TOKEN, 1)
        future = fake.add("mjobs-fixture-333333333333", "d" * 32, self.EXPIRY)
        with patch.object(guard, "docker", side_effect=fake):
            guard.sweep_postgres(apply=False)
            self.assertEqual(fake.removed, [])
            guard.sweep_postgres(apply=True)
        self.assertEqual(fake.removed, [expired])
        self.assertIn(future, fake.containers)

    def test_watchdog_profile_routes_to_postgres_cleanup(self):
        with patch.object(guard, "time") as clock, \
                patch.object(guard, "cleanup_postgres") as cleanup, \
                patch.object(guard, "cleanup") as compose_cleanup:
            clock.time.return_value = 0
            guard.watchdog(self.PROJECT, self.TOKEN, 0, profile="postgres")
        cleanup.assert_called_once_with(self.PROJECT, self.TOKEN, expected_expiry=0)
        compose_cleanup.assert_not_called()

    def test_postgres_path_never_invokes_compose_or_prune(self):
        fake = FakePostgresDocker()
        self.run_profile(fake)
        for args in fake.commands():
            self.assertNotIn("compose", args)
            self.assertNotIn("prune", args)
