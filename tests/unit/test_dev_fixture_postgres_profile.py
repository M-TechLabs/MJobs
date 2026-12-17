"""No-Docker tests for the PostgreSQL-only disposable fixture profile.

Every Docker interaction is served by an in-memory fake that honours label
filters and rejects any command outside the expected set, so these tests never
start or remove a real container.
"""
import contextlib
import hashlib
import io
import json
import os
import re
from unittest import TestCase
from unittest.mock import Mock, patch

from tools import dev_fixture_guard as guard

INHERITED_DATABASE_TARGETS = (
    "MJOBS_DATABASE_URL", "MJOBS_DATABASE_URL_FILE", "MJOBS_ACCEPTANCE_HISTORY_DB",
    "DATABASE_URL", "MJOBS_TEST_POSTGRES_URL", "MJOBS_57_DISPOSABLE_POSTGRES_URL",
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD", "PGPASSFILE",
    "PGSERVICE", "PGSERVICEFILE", "PGDATABASE", "PGOPTIONS", "PGSSLMODE",
    "PGSYSCONFDIR", "PGCONNECT_TIMEOUT", "POSTGRES_URL",
)


def _filters(args):
    values = []
    for index, value in enumerate(args):
        if value == "--filter":
            values.append(args[index + 1])
    return values


class FakePostgresDocker:
    IMAGE_ID = guard.POSTGRES_IMAGE_ID

    def __init__(self, *, ready_after=1, port_lines=("127.0.0.1:55555",),
                 rm_error=None, rm_noop=False, image_present=True, image_id=None):
        self.containers = {}
        self.calls = []
        self.ready_after = ready_after
        self.probes = 0
        self.port_lines = list(port_lines)
        self.rm_error = rm_error
        self.rm_noop = rm_noop
        self.image_present = image_present
        self.image_id = image_id or self.IMAGE_ID
        self.removed = []

    def add(self, name, token, expiry, *, status="exited", image=None, labels=None,
            profile=True):
        cid = hashlib.sha256(f"{name}{token}{expiry}".encode()).hexdigest()
        base = {guard.TOKEN_LABEL: token, guard.EXPIRY_LABEL: str(expiry)}
        if profile:
            base[guard.POSTGRES_PROFILE_LABEL] = guard.POSTGRES_PROFILE
        base.update(labels or {})
        self.containers[cid] = {
            "Id": cid, "Name": f"/{name}", "Image": image or self.IMAGE_ID,
            "Config": {"Labels": base}, "Mounts": [], "State": {"Status": status},
        }
        return cid

    def _matching(self, args):
        filters = _filters(args)
        running_only = "-a" not in "".join(args[:3]) and "-aq" not in args
        rows = []
        for cid, row in self.containers.items():
            labels = row["Config"]["Labels"]
            if running_only and row["State"]["Status"] != "running":
                continue
            ok = True
            for expression in filters:
                key, _, value = expression.partition("=")
                if key != "label":
                    raise AssertionError(f"unexpected filter {expression}")
                label_key, has_value, label_value = value.partition("=")
                if label_key not in labels or (has_value and labels[label_key] != label_value):
                    ok = False
            if ok:
                rows.append(cid)
        return rows

    def __call__(self, *args, env=None, timeout=90):
        self.calls.append((args, env))
        head = args[0]
        if args[:2] == ("image", "inspect"):
            if not self.image_present:
                raise RuntimeError("Docker command failed (1); stderr omitted")
            return self.image_id
        if head == "create":
            name = args[args.index("--name") + 1]
            labels = {}
            for index, value in enumerate(args):
                if value == "--label":
                    key, _, label_value = args[index + 1].partition("=")
                    labels[key] = label_value
            cid = hashlib.sha256(f"create:{name}".encode()).hexdigest()
            self.containers[cid] = {
                "Id": cid, "Name": f"/{name}", "Image": self.image_id,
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
            return "\n".join(self._matching(args))
        if head == "inspect":
            ids = args[3:]
            if "{{json .Config.Labels}}" in args:
                return "\n".join(json.dumps(self.containers[cid]["Config"]["Labels"])
                                 for cid in ids)
            return "\n".join(json.dumps(self.containers[cid]) for cid in ids)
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

    def run_profile(self, fake, *, child_returncode=0, child_effect=None, watchdog=None,
                    extra=()):
        watchdog = watchdog or Mock(poll=Mock(return_value=None))
        child = Mock(returncode=child_returncode)
        child_run = Mock(return_value=child, side_effect=child_effect)
        with patch.object(guard, "docker", side_effect=fake), \
                patch.object(guard, "spawn_watchdog", return_value=watchdog) as spawn, \
                patch.object(guard.subprocess, "run", child_run) as run_child, \
                patch.object(guard.time, "sleep"):
            code = guard.main(["run", "--profile", "postgres", *extra,
                               "--", "python", "-c", "pass"])
        return code, watchdog, spawn, run_child

    # --- full flow, child environment and exact-ID removal -----------------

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
        for args in fake.commands():
            self.assertFalse(password in " ".join(args), "secret leaked into docker argv")
        self.assertFalse(password in " ".join(run_child.call_args.args[0]), "secret leaked")
        create_env = next(env for args, env in fake.calls if args[0] == "create")
        self.assertEqual(create_env["POSTGRES_PASSWORD"], password)
        create_args = next(args for args, _ in fake.calls if args[0] == "create")
        self.assertIn("POSTGRES_PASSWORD", create_args)
        self.assertNotIn(f"POSTGRES_PASSWORD={password}", create_args)
        self.assertEqual(len(fake.removed), 1)
        self.assertEqual(fake.containers, {})
        watchdog.terminate.assert_called_once()
        # The watchdog is bound to the exact container identity returned by create.
        self.assertEqual(spawn.call_args.kwargs["container_id"], fake.removed[0])

    def test_child_sees_only_fixture_values_for_every_database_target(self):
        source = {name: f"sentinel-{index}" for index, name in
                  enumerate(INHERITED_DATABASE_TARGETS)}
        source.update({"PATH": os.environ.get("PATH", ""), "KEEP_ME": "1"})
        fake = FakePostgresDocker()
        with patch.dict(os.environ, source, clear=True):
            code, _, _, run_child = self.run_profile(fake)
        self.assertEqual(code, 0)
        child_env = run_child.call_args.kwargs["env"]
        dsn = child_env["MJOBS_TEST_POSTGRES_URL"]
        for name in INHERITED_DATABASE_TARGETS:
            if name in ("MJOBS_TEST_POSTGRES_URL", "MJOBS_57_DISPOSABLE_POSTGRES_URL"):
                self.assertEqual(child_env[name], dsn)
            else:
                self.assertNotIn(name, child_env, name)
        for name in INHERITED_DATABASE_TARGETS:
            self.assertNotIn(source[name], child_env.values(), "inherited target leaked")
        self.assertFalse([key for key in child_env if key.upper().startswith("PG")
                          and key not in ("MJOBS_TEST_POSTGRES_URL",)])
        self.assertEqual(child_env["KEEP_ME"], "1")

    def test_strip_rule_covers_pg_prefix_and_database_names(self):
        for name in ("PGFOO", "pgbar", "MJOBS_SOMETHING_DATABASE_URL", "DATABASE_URL",
                     "POSTGRES_PASSWORD", "MJOBS_X_DSN", "MJOBS_OTHER_DB"):
            self.assertTrue(guard.postgres_target_variable(name), name)
        for name in ("PATH", "HOME", "MJOBS_TIMEOUT", "COMPOSE_PROJECT_NAME"):
            self.assertFalse(guard.postgres_target_variable(name), name)

    def test_create_arguments_enforce_isolation_limits_and_labels(self):
        args = guard.postgres_create_arguments(self.PROJECT, self.TOKEN, self.EXPIRY,
                                               guard.POSTGRES_IMAGE_ID)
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
        self.assertEqual(args[-1], guard.POSTGRES_IMAGE_ID)
        for forbidden in ("-v", "--volume", "--mount", "--network", "--rm", "--privileged"):
            self.assertNotIn(forbidden, args)

    def test_image_digest_is_pinned_and_checked_before_any_container(self):
        self.assertRegex(guard.POSTGRES_IMAGE_ID, r"sha256:[0-9a-f]{64}\Z")
        fake = FakePostgresDocker(image_id="sha256:" + "f" * 64)
        with self.assertRaisesRegex(RuntimeError, "does not match the pinned"):
            self.run_profile(fake)
        self.assertFalse(any(args[0] == "create" for args in fake.commands()))

    def test_cleanup_refuses_container_whose_resolved_image_differs(self):
        fake = FakePostgresDocker()
        cid = fake.add(self.PROJECT, self.TOKEN, self.EXPIRY, status="running",
                       image="sha256:" + "f" * 64)
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN, expected_expiry=self.EXPIRY)
        self.assertEqual(fake.removed, [])
        self.assertIn(cid, fake.containers)

    def test_cleanup_is_bound_to_the_create_returned_container_id(self):
        fake = FakePostgresDocker()
        owned = fake.add(self.PROJECT, self.TOKEN, self.EXPIRY, status="running")
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN, container_id="0" * 64,
                                       expected_expiry=self.EXPIRY)
            self.assertEqual(fake.removed, [])
            guard.cleanup_postgres(self.PROJECT, self.TOKEN, container_id=owned,
                                   expected_expiry=self.EXPIRY)
        self.assertEqual(fake.removed, [owned])

    def test_cleanup_without_id_refuses_ambiguous_token_matches(self):
        fake = FakePostgresDocker()
        fake.add(self.PROJECT, self.TOKEN, self.EXPIRY)
        fake.add(self.PROJECT, self.TOKEN, self.EXPIRY + 1)
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN, expected_expiry=None)
        self.assertEqual(fake.removed, [])

    def test_inventory_honours_label_filters_and_excludes_foreign_containers(self):
        fake = FakePostgresDocker()
        owned = fake.add("mjobs-fixture-444444444444", "e" * 32, self.EXPIRY, status="running")
        fake.add("compose-only-0", "f" * 32, self.EXPIRY, status="running", profile=False,
                 labels={guard.PROJECT_LABEL: "mjobs-fixture-555555555555"})
        fake.add("other-profile-0", "9" * 32, self.EXPIRY, status="running",
                 labels={guard.POSTGRES_PROFILE_LABEL: "something-else"})
        with patch.object(guard, "docker", side_effect=fake):
            ids = [row["Id"] for row in guard.postgres_inventory()]
        self.assertEqual(ids, [owned])

    # --- fail closed: watchdog, CLI exit, run cleanup, timeout, Ctrl-C, crash ----

    def test_watchdog_failure_reports_manual_review_with_exact_container_id(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        cid = fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with patch.object(guard, "docker", side_effect=fake), patch.object(guard.time, "sleep"):
            with self.assertRaises(guard.ManualReviewRequired) as caught:
                guard.watchdog(self.PROJECT, self.TOKEN, 1, profile="postgres", container_id=cid)
        text = str(caught.exception)
        self.assertIn("MANUAL_REVIEW_REQUIRED", text)
        self.assertIn(cid, text)
        self.assertEqual(guard.fail_closed_exit_status(caught.exception), 3)

    def test_watchdog_cli_failure_is_never_a_silent_zero(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        cid = fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with patch.object(guard, "docker", side_effect=fake), patch.object(guard.time, "sleep"):
            with self.assertRaises(guard.ManualReviewRequired):
                guard.main(["watchdog", self.PROJECT, self.TOKEN, "1", "--profile", "postgres",
                            "--container-id", cid])

    def test_cleanup_failure_on_run_reports_manual_review_with_container_id(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        watchdog = Mock(poll=Mock(return_value=None))
        with self.assertRaises(guard.ManualReviewRequired) as caught:
            self.run_profile(fake, watchdog=watchdog)
        self.assertIn("MANUAL_REVIEW_REQUIRED", str(caught.exception))
        created = next(iter(fake.containers))
        self.assertIn(created, str(caught.exception))
        watchdog.terminate.assert_not_called()

    def test_cleanup_verification_detects_surviving_container(self):
        fake = FakePostgresDocker(rm_noop=True)
        cid = fake.add(self.PROJECT, self.TOKEN, self.EXPIRY, status="running")
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaisesRegex(RuntimeError, "remains after removal"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN, expected_expiry=self.EXPIRY)
        self.assertIn(cid, fake.containers)

    def test_child_timeout_cleans_up_and_returns_documented_timeout_status(self):
        fake = FakePostgresDocker()
        watchdog = Mock(poll=Mock(return_value=None))
        code, watchdog, _, _ = self.run_profile(
            fake, child_effect=guard.subprocess.TimeoutExpired("c", 1), watchdog=watchdog)
        self.assertEqual(code, 124)
        self.assertEqual(guard.POSTGRES_EXIT_TIMEOUT, 124)
        self.assertEqual(fake.containers, {})
        watchdog.terminate.assert_called_once()

    def test_run_sweep_cleanup_failure_is_manual_review_with_exact_id(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        expired = fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with patch.object(guard, "docker", side_effect=fake), patch.object(guard.time, "sleep"):
            with self.assertRaises(guard.ManualReviewRequired) as caught:
                guard.sweep_postgres(apply=True)
        text = str(caught.exception)
        self.assertIn("MANUAL_REVIEW_REQUIRED", text)
        self.assertIn(expired, text)
        self.assertEqual(guard.fail_closed_exit_status(caught.exception), 3)

    def test_sweep_apply_cli_cleanup_failure_is_manual_review_not_plain_error(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        expired = fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with patch.object(guard, "sweep"), patch.object(guard, "docker", side_effect=fake):
            with self.assertRaises(guard.ManualReviewRequired) as caught:
                guard.main(["sweep", "--apply"])
        self.assertIn(expired, str(caught.exception))
        self.assertNotIn("Docker command failed", str(caught.exception).split(";")[0])

    def test_startup_sweep_cleanup_failure_stops_before_any_create(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        expired = fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with self.assertRaises(guard.ManualReviewRequired) as caught:
            self.run_profile(fake)
        self.assertIn(expired, str(caught.exception))
        self.assertFalse(any(args[0] == "create" for args in fake.commands()))

    def test_compose_run_sweep_cleanup_failure_is_manual_review_with_exact_id(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        expired = fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with patch.object(guard, "sweep"), patch.object(guard, "docker", side_effect=fake), \
                patch.object(guard.subprocess, "run") as child:
            with self.assertRaises(guard.ManualReviewRequired) as caught:
                guard.main(["run", "--", "python", "-c", "pass"])
        self.assertIn(expired, str(caught.exception))
        child.assert_not_called()

    def test_sweep_cleanup_failure_is_never_a_plain_runtime_error(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        fake.add(self.PROJECT, self.TOKEN, 1, status="exited")
        with patch.object(guard, "docker", side_effect=fake):
            with self.assertRaises(guard.ManualReviewRequired):
                guard.sweep_postgres(apply=True)
            # A failure must never be reported as an ordinary runtime error.
            try:
                guard.sweep_postgres(apply=True)
            except guard.ManualReviewRequired:
                pass
            except RuntimeError:
                self.fail("sweep failure escaped without MANUAL_REVIEW_REQUIRED")

    def test_child_timeout_with_failed_cleanup_is_manual_review(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        with self.assertRaises(guard.ManualReviewRequired):
            self.run_profile(fake, child_effect=guard.subprocess.TimeoutExpired("c", 1))

    def test_ctrl_c_cleans_up_and_returns_interrupt_status(self):
        fake = FakePostgresDocker()
        watchdog = Mock(poll=Mock(return_value=None))
        code, watchdog, _, _ = self.run_profile(fake, child_effect=KeyboardInterrupt(),
                                                watchdog=watchdog)
        self.assertEqual(code, 130)
        self.assertEqual(fake.containers, {})
        watchdog.terminate.assert_called_once()

    def test_ctrl_c_with_failed_cleanup_is_manual_review(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        with self.assertRaises(guard.ManualReviewRequired):
            self.run_profile(fake, child_effect=KeyboardInterrupt())

    def test_child_spawn_failure_cleans_up_and_fails(self):
        fake = FakePostgresDocker()
        with self.assertRaisesRegex(RuntimeError, "OSError"):
            self.run_profile(fake, child_effect=OSError("cannot execute"))
        self.assertEqual(fake.containers, {})

    def test_child_signal_exit_is_reported_as_nonzero(self):
        fake = FakePostgresDocker()
        code, _, _, _ = self.run_profile(fake, child_returncode=-11)
        self.assertEqual(code, 139)
        self.assertEqual(fake.containers, {})

    def test_manual_review_message_carries_no_secret(self):
        fake = FakePostgresDocker(rm_error=RuntimeError("Docker command failed (1)"))
        with self.assertRaises(guard.ManualReviewRequired) as caught:
            self.run_profile(fake)
        password = next(env["POSTGRES_PASSWORD"] for args, env in fake.calls
                        if args[0] == "create")
        self.assertFalse(password in str(caught.exception), "secret leaked")

    # --- secrets on stdout, stderr and the watchdog evidence ---------------

    def test_no_secret_on_stdout_stderr_or_watchdog_command(self):
        fake = FakePostgresDocker()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code, _, spawn, run_child = self.run_profile(fake)
        self.assertEqual(code, 0)
        password = next(env["POSTGRES_PASSWORD"] for args, env in fake.calls
                        if args[0] == "create")
        dsn = run_child.call_args.kwargs["env"]["MJOBS_TEST_POSTGRES_URL"]
        spawn_text = " ".join(str(value) for value in (
            *spawn.call_args.args, *spawn.call_args.kwargs.values()))
        for text in (out.getvalue(), err.getvalue(), spawn_text):
            self.assertFalse(password in text or dsn in text, "secret leaked")
        self.assertIn("Starting disposable PostgreSQL", out.getvalue())

    # --- global budget and sweep consistency --------------------------------

    def test_budget_counts_running_compose_fixture_projects(self):
        fake = FakePostgresDocker()
        fake.add("unused", "c" * 32, self.EXPIRY, status="running", profile=False,
                 labels={guard.PROJECT_LABEL: "mjobs-fixture-111111111111"})
        with self.assertRaisesRegex(RuntimeError, "limit reached"):
            self.run_profile(fake)
        self.assertFalse(any(args[0] == "create" for args in fake.commands()))

    def test_compose_run_refuses_when_a_postgres_fixture_is_running(self):
        fake = FakePostgresDocker()
        fake.add("mjobs-fixture-666666666666", "d" * 32, self.EXPIRY, status="running")
        with patch.object(guard, "sweep"), \
                patch.object(guard, "docker", side_effect=fake), \
                patch.object(guard.subprocess, "run") as child:
            with self.assertRaisesRegex(RuntimeError, "limit reached"):
                guard.main(["run", "--", "python", "-c", "pass"])
        child.assert_not_called()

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

    # --- unchanged small behaviour -----------------------------------------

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

    def test_watchdog_profile_routes_to_postgres_cleanup(self):
        with patch.object(guard, "time") as clock, \
                patch.object(guard, "cleanup_postgres") as cleanup, \
                patch.object(guard, "cleanup") as compose_cleanup:
            clock.time.return_value = 0
            guard.watchdog(self.PROJECT, self.TOKEN, 0, profile="postgres")
        cleanup.assert_called_once_with(self.PROJECT, self.TOKEN, container_id=None,
                                        expected_expiry=0)
        compose_cleanup.assert_not_called()

    def test_postgres_path_never_invokes_compose_or_prune(self):
        fake = FakePostgresDocker()
        self.run_profile(fake)
        for args in fake.commands():
            self.assertNotIn("compose", args)
            self.assertNotIn("prune", args)
