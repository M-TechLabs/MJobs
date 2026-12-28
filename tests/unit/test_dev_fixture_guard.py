"""No-Docker safety tests for the opt-in disposable fixture lifecycle."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

from services.applications.browser_profiles import configured_browser_profile
from tools import dev_fixture_guard as guard


class FixtureGuardTests(TestCase):
    PROJECT = "mjobs-fixture-012345abcdef"
    TOKEN = "a" * 32
    LEASE = "9999999999"
    IMAGE_REF = "mjobs-req292:sha-1ee9f4f4"
    IMAGE_ID = "sha256:" + "c" * 64
    DOCKER_CONTEXT = "desktop-linux"
    DOCKER_ENDPOINT = "npipe:////./pipe/dockerdesktoplinuxengine"

    def recovery_environment(self, expiry=1234567890, port=18741, mock_scenario=None):
        return guard.fixture_environment(
            self.PROJECT, self.TOKEN, expiry, port, recovery_mode=True,
            image_ref=self.IMAGE_REF, image_id=self.IMAGE_ID,
            docker_context=self.DOCKER_CONTEXT, docker_endpoint=self.DOCKER_ENDPOINT,
            mock_scenario=mock_scenario)

    def write_recovery_dotenv(self, root, expiry=1234567890):
        env = self.recovery_environment(expiry=expiry)
        path = guard.recovery_environment_file(
            self.PROJECT, self.TOKEN, expiry, environment=env)
        return env, path

    def test_recovery_browser_profile_validates_in_controlled_process_and_dotenv(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp)), \
                patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "personal-profile"}):
            env, dotenv = self.write_recovery_dotenv(Path(temp))
            for controlled_env in (env, guard.read_recovery_dotenv(dotenv)):
                with patch.dict(os.environ, controlled_env, clear=True):
                    self.assertEqual(configured_browser_profile(), "default")

    def test_recovery_scenario_ignores_inherited_overlays_and_checks_dotenv(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp)), \
                patch.dict(os.environ, {"MJOBS_MOCK_SCENARIO": "coverage",
                                        "COMPOSE_FILE": "foreign.yml",
                                        "COMPOSE_ENV_FILES": "foreign.env"}):
            self.assertEqual(self.recovery_environment()["MJOBS_MOCK_SCENARIO"], "baseline")
            env = self.recovery_environment(mock_scenario="native-greenhouse")
            dotenv = guard.recovery_environment_file(
                self.PROJECT, self.TOKEN, 1234567890, environment=env)
            self.assertEqual(guard.read_recovery_dotenv(dotenv)["MJOBS_MOCK_SCENARIO"],
                             "native-greenhouse")
            self.assertEqual(env["COMPOSE_ENV_FILES"], str(dotenv))
            self.assertEqual(env["COMPOSE_FILE"], os.pathsep.join(guard.compose_files(True)))
            with self.assertRaisesRegex(RuntimeError, "differs from admitted environment"):
                guard.recovery_environment_file(
                    self.PROJECT, self.TOKEN, 1234567890,
                    environment=self.recovery_environment(mock_scenario="native-lever"))
            dotenv.write_text(dotenv.read_text().replace("native-greenhouse", "coverage"))
            with self.assertRaisesRegex(RuntimeError, "dotenv identity is invalid"):
                guard.recovery_environment_file(self.PROJECT, self.TOKEN, 1234567890)

    def test_mock_scenario_rejected_before_docker_or_dotenv_on_bad_admission(self):
        for recovery, scenario in ((False, "native-lever"), (True, "coverage")):
            with self.subTest(recovery=recovery, scenario=scenario), \
                    patch.object(guard, "docker") as docker, \
                    patch.object(guard, "recovery_environment_file") as dotenv:
                args = argparse.Namespace(recovery=recovery, build=False, mock_scenario=scenario,
                                          command=["python"])
                with self.assertRaisesRegex(ValueError, "mock scenario"):
                    guard.run(args)
                docker.assert_not_called()
                dotenv.assert_not_called()

    def test_docker_output_preserves_utf8_diagnostics_on_windows(self):
        result = Mock(returncode=0, stdout="migrate ✓\n")
        with patch.object(guard.subprocess, "run", return_value=result) as run:
            self.assertEqual(guard.docker("compose", "version"), "migrate ✓")
        self.assertEqual(run.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(run.call_args.kwargs.get("errors"), "replace")

    def labelled(self, **overrides):
        row = {
            guard.PROJECT_LABEL: self.PROJECT,
            guard.TOKEN_LABEL: self.TOKEN,
            guard.EXPIRY_LABEL: self.LEASE,
            guard.SERVICE_LABEL: "api",
        }
        row.update(overrides)
        return row

    def recovery_labelled(self, **overrides):
        return self.labelled(**{guard.MODE_LABEL: guard.RECOVERY_MODE}, **overrides)

    def recovery_resources(self, **overrides):
        labels = {guard.PROJECT_LABEL: self.PROJECT, guard.TOKEN_LABEL: self.TOKEN,
                  guard.EXPIRY_LABEL: self.LEASE, guard.MODE_LABEL: guard.RECOVERY_MODE}
        labels.update(overrides)
        return ([{"Name": f"{self.PROJECT}_{name}", "Labels": dict(labels)}
                 for name in guard.VOLUMES],
                [{"Name": f"{self.PROJECT}_{name}", "Labels": dict(labels)}
                 for name in guard.NETWORKS])

    def test_reject_unowned_container_before_destructive_command(self):
        with patch.object(guard, "containers", return_value=[
            self.labelled(), self.labelled(**{guard.TOKEN_LABEL: "other"}),
        ]), patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "unowned container"):
                guard.verify_owned(self.PROJECT, self.TOKEN)
            docker.assert_not_called()

    def test_reject_non_fixture_project_even_with_matching_token(self):
        with patch.object(guard, "containers") as containers:
            with self.assertRaises(ValueError):
                guard.verify_owned("mjobs-micro", self.TOKEN)
            containers.assert_not_called()

    def test_cleanup_only_verified_identity_and_no_global_prune(self):
        calls = []
        def fake_docker(*args, **kwargs):
            calls.append((args, kwargs))
            return ""
        with patch.object(guard, "containers", return_value=[self.labelled()]), \
             patch.object(guard, "docker", side_effect=fake_docker):
            guard.cleanup(self.PROJECT, self.TOKEN)
        action = calls[-1]
        self.assertIn("--project-name", action[0])
        self.assertIn(self.PROJECT, action[0])
        self.assertIn("down", action[0])
        self.assertIn("--volumes", action[0])
        self.assertNotIn("prune", action[0])
        self.assertEqual(action[1]["env"]["MJOBS_DEV_GUARD_TOKEN"], self.TOKEN)
        self.assertEqual(action[1]["env"]["MJOBS_DEV_GUARD_EXPIRES"], self.LEASE)

    def test_reject_unexpected_volume_before_down(self):
        def fake_docker(*args, **kwargs):
            return "otherproject_database" if args[:2] == ("volume", "ls") else ""
        with patch.object(guard, "containers", return_value=[self.labelled()]), \
             patch.object(guard, "docker", side_effect=fake_docker):
            with self.assertRaisesRegex(RuntimeError, "unexpected project volume"):
                guard.cleanup(self.PROJECT, self.TOKEN)

    def test_expired_sweep_ignores_legacy_and_future(self):
        rows = [
            {"project": "mjobs-fixture-111111111111", "managed": False,
             "expires": None, "token": None, "containers": 3},
            {"project": self.PROJECT, "managed": True,
             "expires": "1", "token": self.TOKEN, "containers": 4},
            {"project": "mjobs-fixture-222222222222", "managed": True,
             "expires": self.LEASE, "token": "b" * 32, "containers": 3},
        ]
        with patch.object(guard, "inventory", return_value=rows), \
             patch.object(guard, "recovery_resource_inventory", return_value=[]), \
             patch.object(guard, "cleanup") as cleanup:
            guard.sweep(apply=False)
            cleanup.assert_not_called()
            guard.sweep(apply=True)
            cleanup.assert_called_once_with(self.PROJECT, self.TOKEN)

    def test_environment_is_synthetic_and_drops_other_compose_files(self):
        with patch.dict(os.environ, {"COMPOSE_FILE": "danger.yml",
                                     "POSTGRES_PASSWORD": "production-pass"}):
            env = guard.fixture_environment(self.PROJECT, self.TOKEN, 1234567890, 18741)
        self.assertNotIn("COMPOSE_FILE", env)
        self.assertTrue(env["POSTGRES_PASSWORD"] != "production-pass")
        self.assertEqual(env["COMPOSE_PROJECT_NAME"], self.PROJECT)
        self.assertEqual(env["MJOBS_OPERATION_MODE"], "FIXTURE")
        self.assertEqual(env["MJOBS_COMPOSE_MOCK"], "1")

    def test_recovery_mode_uses_only_fixed_root_first_compose_file_list(self):
        expected = tuple(str(path.resolve()) for path in (
            guard.COMPOSE, guard.OVERRIDE, guard.RECOVERY_OVERRIDE))
        default = guard.compose_args(self.PROJECT)
        recovery = guard.compose_args(self.PROJECT, recovery_mode=True)
        default_files = tuple(default[index + 1] for index, item in enumerate(default[:-1])
                              if item == "--file")
        recovery_files = tuple(recovery[index + 1] for index, item in enumerate(recovery[:-1])
                               if item == "--file")
        self.assertEqual(default_files, expected[:2])
        self.assertEqual(recovery_files, expected)
        self.assertEqual(recovery_files[0], str(guard.COMPOSE.resolve()))
        self.assertNotIn("--env-file", default)

    def test_recovery_child_environment_gets_exact_compose_list_and_fixture_mode(self):
        expected = os.pathsep.join(guard.compose_files(recovery_mode=True))
        with patch.dict(os.environ, {"COMPOSE_FILE": "foreign-compose.yml",
                                     "POSTGRES_PASSWORD": "production-pass"}):
            env = self.recovery_environment()
        self.assertEqual(env["COMPOSE_FILE"], expected)
        self.assertEqual(env["COMPOSE_PROJECT_NAME"], self.PROJECT)
        self.assertEqual(env["MJOBS_OPERATION_MODE"], "FIXTURE")
        self.assertEqual(env["MJOBS_COMPOSE_MOCK"], "1")
        self.assertNotEqual(env["POSTGRES_PASSWORD"], "production-pass")
        self.assertEqual(env["MJOBS_EXTERNAL_SUBMISSIONS_ENABLED"], "0")
        self.assertEqual(env["MJOBS_OPENAI_API_KEY"], "")
        self.assertEqual(env["MJOBS_OPENAI_BASE_URL"], "http://127.0.0.1:9/v1")
        self.assertEqual(env.get("OPENAI_API_KEY"), "")
        self.assertEqual(env["MJOBS_IMAGE"], self.IMAGE_ID)
        self.assertEqual(env["MJOBS_RECOVERY_IMAGE_REF"], self.IMAGE_REF)
        self.assertEqual(env["MJOBS_RECOVERY_IMAGE_ID"], self.IMAGE_ID)
        self.assertEqual(env["MJOBS_RECOVERY_DOCKER_CONTEXT"], self.DOCKER_CONTEXT)

    def test_recovery_environment_drops_poisoned_host_values_and_uses_controlled_dotenv(self):
        secret = "POISON-SECRET-MUST-NOT-ESCAPE"
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp)), \
                patch.dict(os.environ, {
                    "COMPOSE_FILE": "foreign-compose.yml",
                    "COMPOSE_ENV_FILES": "foreign.env",
                    "OPENAI_API_KEY": secret,
                    "AZURE_OPENAI_API_KEY": secret,
                    "POSTGRES_PASSWORD": "POISON_DB_PASSWORD",
                    "MJOBS_CREDENTIAL_ENCRYPTION_KEY": "POISON_VAULT_KEY",
                    "MJOBS_OPENAI_API_KEY": secret,
                    "MJOBS_OPENAI_BASE_URL": "https://production.invalid/v1",
                    "MJOBS_PUBLIC_HOST": "production.invalid",
                    "MJOBS_EXTERNAL_SUBMISSIONS_ENABLED": "1",
                    "HTTPS_PROXY": "http://proxy.invalid:8080",
                    "DOCKER_CONTEXT": "default",
                    "DOCKER_HOST": "ssh://remote.invalid",
                }, clear=False):
            env = self.recovery_environment()
            path = guard.recovery_environment_file(self.PROJECT, self.TOKEN, 1234567890,
                                                   environment=env)
            text = path.read_text(encoding="utf-8")
            recovery_args = guard.compose_args(self.PROJECT, recovery_mode=True)
        self.assertEqual(env["DOCKER_HOST"], self.DOCKER_ENDPOINT)
        self.assertNotIn("DOCKER_CONTEXT", env)
        self.assertEqual(env["COMPOSE_FILE"], os.pathsep.join(guard.compose_files(True)))
        self.assertTrue("HTTPS_PROXY" not in env)
        self.assertEqual(env.get("OPENAI_API_KEY"), "")
        self.assertEqual(env["MJOBS_OPENAI_API_KEY"], "")
        self.assertEqual(env["MJOBS_OPENAI_BASE_URL"], "http://127.0.0.1:9/v1")
        self.assertEqual(env["MJOBS_PUBLIC_HOST"], "")
        self.assertEqual(env["MJOBS_EXTERNAL_SUBMISSIONS_ENABLED"], "0")
        self.assertTrue(secret not in text)
        self.assertTrue("production.invalid" not in text)
        env_file_index = recovery_args.index("--env-file")
        self.assertEqual(recovery_args[env_file_index + 1], str(path))
        self.assertEqual(env["COMPOSE_ENV_FILES"], str(path))

    def test_recovery_rejects_poisoned_controlled_dotenv_without_echoing_values(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp)):
            env = self.recovery_environment()
            path = guard.recovery_environment_file(self.PROJECT, self.TOKEN, 1234567890,
                                                   environment=env)
            content = path.read_text(encoding="utf-8").replace(
                "MJOBS_OPENAI_API_KEY=", "MJOBS_OPENAI_API_KEY=DOTENV-POISON")
            content = content.replace("POSTGRES_PASSWORD=", "POSTGRES_PASSWORD=DOTENV-DB-POISON")
            content = content.replace("MJOBS_OPENAI_BASE_URL=http://127.0.0.1:9/v1",
                                      "MJOBS_OPENAI_BASE_URL=https://production.invalid/v1")
            content = content.replace(f"MJOBS_RECOVERY_IMAGE_ID={self.IMAGE_ID}",
                                      "MJOBS_RECOVERY_IMAGE_ID=sha256:" + "d" * 64)
            path.write_text(content, encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "dotenv identity is invalid") as error:
                guard.recovery_environment_file(self.PROJECT, self.TOKEN, 1234567890,
                                                environment=env)
            self.assertNotIn("DOTENV-POISON", str(error.exception))

    def test_docker_failure_omits_secret_stderr(self):
        secret = "DOCKER-STDERR-SECRET"
        with patch.object(guard.subprocess, "run", return_value=Mock(
                returncode=1, stderr=f"failed with {secret}")):
            with self.assertRaises(RuntimeError) as error:
                guard.docker("compose", "config")
        self.assertNotIn(secret, str(error.exception))

    def test_remote_and_ambiguous_docker_endpoints_are_rejected(self):
        for endpoint in ("tcp://engine.example:2376", "ssh://engine.example",
                         "tcp://user:pass@127.0.0.1:2376", "tcp://127.0.0.1:2376/path",
                         " tcp://127.0.0.1:2376"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaisesRegex(ValueError, "endpoint"):
                    guard.normalize_local_docker_endpoint(endpoint)

    def test_context_validation_rejects_remote_endpoint_before_mutation(self):
        calls = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            return "desktop-linux" if args[:2] == ("context", "show") else "tcp://remote.invalid:2376"

        with patch.object(guard, "docker", side_effect=fake_docker):
            with self.assertRaisesRegex(ValueError, "local engine endpoint"):
                guard.validate_local_docker_context(self.DOCKER_CONTEXT)
        self.assertEqual(calls, [("context", "show"),
                                 ("context", "inspect", self.DOCKER_CONTEXT,
                                  "--format", "{{.Endpoints.docker.Host}}")])

    def test_context_discovery_returns_socket_binding_without_context_override(self):
        poisoned = {"DOCKER_CONTEXT": "other", "DOCKER_HOST": "ssh://remote.invalid",
                    "DOCKER_TLS_VERIFY": "1"}
        with patch.object(guard, "docker", side_effect=[
                self.DOCKER_CONTEXT, "npipe:////./pipe/dockerDesktopLinuxEngine"]) as docker:
            context, endpoint, env = guard.validate_local_docker_context(
                self.DOCKER_CONTEXT, environment=poisoned)
        self.assertEqual(context, self.DOCKER_CONTEXT)
        self.assertEqual(endpoint, self.DOCKER_ENDPOINT)
        self.assertEqual(env, {"DOCKER_HOST": self.DOCKER_ENDPOINT})
        for call in docker.call_args_list:
            self.assertEqual(call.kwargs["env"], {"DOCKER_CONTEXT": self.DOCKER_CONTEXT})

    def test_image_admission_rejects_stale_tag_and_missing_immutable_id(self):
        with patch.object(guard, "docker", side_effect=[self.IMAGE_ID, "sha256:" + "d" * 64]):
            with self.assertRaisesRegex(RuntimeError, "tag does not match"):
                guard.validate_local_campaign_image(
                    self.IMAGE_REF, self.IMAGE_ID, {"DOCKER_HOST": self.DOCKER_ENDPOINT})
        with patch.object(guard, "docker", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "ID is not present locally"):
                guard.validate_local_campaign_image(
                    self.IMAGE_REF, self.IMAGE_ID, {"DOCKER_HOST": self.DOCKER_ENDPOINT})

    def test_image_admission_rejects_invalid_ref_or_digest_without_docker(self):
        with patch.object(guard, "docker") as docker:
            for image_ref, image_id in (("latest", self.IMAGE_ID),
                                        (self.IMAGE_REF, "sha256:not-a-digest")):
                with self.subTest(image_ref=image_ref, image_id=image_id):
                    with self.assertRaises(ValueError):
                        guard.validate_local_campaign_image(
                            image_ref, image_id, {"DOCKER_HOST": self.DOCKER_ENDPOINT})
            docker.assert_not_called()

    def test_recovery_run_uses_same_mode_for_start_child_watchdog_and_failure_cleanup(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        args = argparse.Namespace(ttl_minutes=60, max_fixtures=1, port=18741,
                                  build=False, recovery=True, mock_scenario="native-lever",
                                  image_ref=self.IMAGE_REF, image_id=self.IMAGE_ID,
                                  docker_context=self.DOCKER_CONTEXT,
                                  command=["--", "python", "-m", "cli.compose_recovery"])
        watchdog = Mock()
        watchdog.poll.return_value = None
        child = Mock(returncode=7)
        docker_calls = []
        def fake_docker(*command, **kwargs):
            docker_calls.append((command, kwargs))
            return ""
        with patch.object(guard, "sweep") as sweep, \
             patch.object(guard, "validate_local_docker_context",
                          return_value=(self.DOCKER_CONTEXT, self.DOCKER_ENDPOINT,
                                        {"DOCKER_HOST": self.DOCKER_ENDPOINT})), \
             patch.object(guard, "validate_local_campaign_image", return_value=self.IMAGE_ID), \
             patch.object(guard, "containers", return_value=[]), \
             patch.object(guard, "project_resources", return_value={
                 "containers": [], "volumes": [], "networks": []}), \
             patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp.name)), \
             patch.object(guard, "spawn_watchdog", return_value=watchdog) as spawn, \
             patch.object(guard, "docker", side_effect=fake_docker), \
             patch.object(guard, "cleanup") as cleanup, \
             patch.object(guard.subprocess, "run", return_value=child) as run_child:
            code = guard.run(args)
        self.assertEqual(code, 7)
        sweep.assert_not_called()
        project = next(kwargs["env"]["COMPOSE_PROJECT_NAME"]
                       for _, kwargs in docker_calls if "COMPOSE_PROJECT_NAME" in kwargs["env"])
        child_env = run_child.call_args.kwargs["env"]
        expected_files = os.pathsep.join(guard.compose_files(recovery_mode=True))
        self.assertEqual(child_env["COMPOSE_FILE"], expected_files)
        up, up_kwargs = next((call, kwargs) for call, kwargs in docker_calls if "up" in call)
        self.assertEqual(tuple(up[index + 1] for index, item in enumerate(up[:-1]) if item == "--file"),
                         guard.compose_files(recovery_mode=True))
        self.assertEqual(up_kwargs["env"]["COMPOSE_FILE"], expected_files)
        self.assertIn("--no-build", up)
        self.assertNotIn("--build", up)
        for environment in (child_env, up_kwargs["env"], cleanup.call_args.kwargs["env"]):
            self.assertEqual(environment["DOCKER_HOST"], self.DOCKER_ENDPOINT)
            self.assertEqual(environment["MJOBS_MOCK_SCENARIO"], "native-lever")
            self.assertNotIn("DOCKER_CONTEXT", environment)
        self.assertEqual(spawn.call_args.args[0], project)
        self.assertTrue(spawn.call_args.kwargs["recovery_mode"])
        self.assertTrue(cleanup.call_args.kwargs["recovery_mode"])
        self.assertEqual(cleanup.call_args.kwargs["env"]["COMPOSE_FILE"], expected_files)
        self.assertEqual(cleanup.call_args.kwargs["env"]["COMPOSE_ENV_FILES"],
                         up_kwargs["env"]["COMPOSE_ENV_FILES"])
        self.assertEqual(cleanup.call_args.kwargs["env"]["MJOBS_EXTERNAL_SUBMISSIONS_ENABLED"], "0")
        self.assertEqual(cleanup.call_args.kwargs["env"]["MJOBS_OPENAI_API_KEY"], "")
        up_args = next(call for call, _ in docker_calls if "up" in call)
        self.assertIn("--env-file", up_args)
        self.assertEqual(child_env.get("OPENAI_API_KEY"), "")
        watchdog.terminate.assert_called_once()

    def test_recovery_run_rejects_engine_or_image_before_sweep_or_compose(self):
        args = argparse.Namespace(ttl_minutes=60, max_fixtures=1, port=18741,
                                  build=False, recovery=True,
                                  image_ref=self.IMAGE_REF, image_id=self.IMAGE_ID,
                                  docker_context=self.DOCKER_CONTEXT,
                                  command=["--", "python", "-c", "pass"])
        with patch.object(guard, "validate_local_docker_context",
                          side_effect=RuntimeError("remote engine")), \
                patch.object(guard, "sweep") as sweep, \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "remote engine"):
                guard.run(args)
        sweep.assert_not_called()
        docker.assert_not_called()

        with patch.object(guard, "validate_local_docker_context",
                          return_value=(self.DOCKER_CONTEXT, self.DOCKER_ENDPOINT,
                                        {"DOCKER_HOST": self.DOCKER_ENDPOINT})), \
                patch.object(guard, "validate_local_campaign_image",
                             side_effect=RuntimeError("stale image")), \
                patch.object(guard, "sweep") as sweep, \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "stale image"):
                guard.run(args)
        sweep.assert_not_called()
        docker.assert_not_called()

    def test_recovery_build_is_rejected_before_preflight_or_writes(self):
        args = argparse.Namespace(build=True, recovery=True, command=["python"])
        with patch.object(guard, "docker") as docker, \
                patch.object(guard, "sweep") as sweep, \
                patch.object(guard, "recovery_environment_file") as dotenv:
            with self.assertRaisesRegex(ValueError, "forbids --build"):
                guard.run(args)
        docker.assert_not_called()
        sweep.assert_not_called()
        dotenv.assert_not_called()

    def test_recovery_cleanup_rejects_default_or_mixed_mode_container_before_docker(self):
        with patch.object(guard, "containers", return_value=[self.labelled()]), \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "unowned container"):
                guard.verify_owned(self.PROJECT, self.TOKEN, recovery_mode=True)
            docker.assert_not_called()

    def test_recovery_cleanup_checks_token_expiry_and_mode_labels_on_resources(self):
        row = self.recovery_labelled()
        volumes, networks = self.recovery_resources()
        network_ids = [f"network-{index}" for index, _ in enumerate(guard.NETWORKS)]
        def fake_docker(*args, **kwargs):
            if args[:2] == ("volume", "ls"):
                return "\n".join(f"{self.PROJECT}_{name}" for name in guard.VOLUMES)
            if args[:2] == ("volume", "inspect"):
                return "\n".join(json.dumps(resource) for resource in volumes)
            if args[:2] == ("network", "ls"):
                return "\n".join(network_ids)
            if args[:2] == ("network", "inspect") and args[2] == "--format":
                return "\n".join(json.dumps(resource) for resource in networks)
            self.fail(f"Unexpected command: {args}")
        with patch.object(guard, "containers", return_value=[row]), \
                patch.object(guard, "docker", side_effect=fake_docker):
            self.assertTrue(guard.verify_owned(self.PROJECT, self.TOKEN, recovery_mode=True))

    def test_recovery_cleanup_accepts_owned_resource_only_partial_start(self):
        volumes, networks = self.recovery_resources()
        with patch.object(guard, "containers", return_value=[]), \
                patch.object(guard, "inspect_resources", side_effect=[volumes, networks]):
            self.assertEqual(guard.verify_owned(self.PROJECT, self.TOKEN, recovery_mode=True),
                             self.LEASE)

    def test_recovery_resource_only_cleanup_rejects_mixed_unowned_or_ambiguous_resources(self):
        good_volumes, good_networks = self.recovery_resources()
        bad_cases = [
            ("volume", {guard.TOKEN_LABEL: "b" * 32}, None, "resource ownership"),
            ("network", {guard.MODE_LABEL: "default"}, None, "resource ownership"),
            ("volume", {guard.EXPIRY_LABEL: "8888888888"}, None, "ambiguous fixture lease"),
            ("network", {guard.PROJECT_LABEL: "mjobs-fixture-ffffffffffff"}, None, "resource ownership"),
            ("volume", {}, f"{self.PROJECT}_foreign", "resource ownership"),
        ]
        for kind, changes, name, message in bad_cases:
            with self.subTest(case=message):
                volumes = [dict(row, Name=name or row["Name"],
                                Labels={**row["Labels"], **changes})
                           for row in good_volumes]
                networks = [dict(row, Name=name or row["Name"],
                                 Labels={**row["Labels"], **changes})
                            for row in good_networks]
                with patch.object(guard, "containers", return_value=[]), \
                        patch.object(guard, "inspect_resources",
                                     side_effect=[volumes if kind == "volume" else good_volumes,
                                                  networks if kind == "network" else good_networks]):
                    with self.assertRaisesRegex(RuntimeError, message):
                        guard.verify_owned(self.PROJECT, self.TOKEN, recovery_mode=True)

    def test_recovery_cleanup_noop_when_failed_start_created_no_resources(self):
        with patch.object(guard, "containers", return_value=[]), \
                patch.object(guard, "inspect_resources", side_effect=[[], []]), \
                patch.object(guard, "docker") as docker:
            self.assertFalse(guard.verify_owned(self.PROJECT, self.TOKEN, recovery_mode=True))
            docker.assert_not_called()

    def test_recovery_resource_only_cleanup_uses_validated_project_and_config_set(self):
        volumes, networks = self.recovery_resources()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        calls = []
        with patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp.name)), \
                patch.object(guard, "containers", return_value=[]), \
                patch.object(guard, "inspect_resources", side_effect=[volumes, networks]), \
                patch.object(guard, "docker",
                             side_effect=lambda *args, **kwargs: calls.append((args, kwargs)) or ""):
            self.write_recovery_dotenv(Path(temp.name), expiry=int(self.LEASE))
            guard.cleanup(self.PROJECT, self.TOKEN, recovery_mode=True)
        self.assertEqual(len(calls), 1)
        down, options = calls[0]
        self.assertIn("down", down)
        files = tuple(down[index + 1] for index, item in enumerate(down[:-1]) if item == "--file")
        self.assertEqual(files, guard.compose_files(recovery_mode=True))
        self.assertIn("--env-file", down)
        self.assertEqual(options["env"]["MJOBS_DEV_GUARD_TOKEN"], self.TOKEN)
        self.assertEqual(options["env"]["MJOBS_DEV_GUARD_EXPIRES"], self.LEASE)
        self.assertEqual(options["env"]["MJOBS_IMAGE"], self.IMAGE_ID)
        self.assertEqual(options["env"]["DOCKER_HOST"], self.DOCKER_ENDPOINT)
        self.assertEqual(options["env"]["MJOBS_EXTERNAL_SUBMISSIONS_ENABLED"], "0")

    def test_recovery_inventory_and_expiry_sweep_find_resource_only_project(self):
        volumes, networks = self.recovery_resources()
        with patch.object(guard, "containers", return_value=[]), \
                patch.object(guard, "inspect_resources", side_effect=[volumes, networks]):
            rows = guard.recovery_resource_inventory()
        self.assertEqual(rows, [{"project": self.PROJECT, "containers": 0,
                                 "resources": len(volumes) + len(networks),
                                 "managed": True, "expires": self.LEASE,
                                 "token": self.TOKEN, "mode": guard.RECOVERY_MODE}])
        with patch.object(guard, "inventory", return_value=[]), \
                patch.object(guard, "recovery_resource_inventory", return_value=rows), \
                patch.object(guard, "time") as clock, patch.object(guard, "cleanup") as cleanup:
            clock.time.return_value = int(self.LEASE) + 1
            guard.sweep(apply=True)
        cleanup.assert_called_once_with(self.PROJECT, self.TOKEN, env=None,
                                        recovery_mode=True)

    def test_recovery_sweep_carries_admitted_engine_into_cleanup(self):
        row = {"project": self.PROJECT, "managed": True, "expires": "1",
               "token": self.TOKEN, "containers": 0, "mode": guard.RECOVERY_MODE}
        engine = {"DOCKER_HOST": self.DOCKER_ENDPOINT}
        with patch.object(guard, "inventory", return_value=[row]), \
                patch.object(guard, "recovery_resource_inventory", return_value=[]), \
                patch.object(guard, "time") as clock, patch.object(guard, "cleanup") as cleanup:
            clock.time.return_value = 2
            guard.sweep(apply=True, recovery_only=True, env=engine)
        cleanup.assert_called_once_with(self.PROJECT, self.TOKEN, env=engine,
                                        recovery_mode=True)

    def test_recovery_cleanup_uses_same_root_first_compose_list(self):
        row = self.recovery_labelled()
        calls = []
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp.name)), \
                patch.object(guard, "validate_local_docker_context",
                             return_value=(self.DOCKER_CONTEXT, self.DOCKER_ENDPOINT,
                                           {"DOCKER_HOST": self.DOCKER_ENDPOINT})), \
                patch.object(guard, "validate_local_campaign_image",
                             return_value=self.IMAGE_ID), \
                patch.object(guard, "verify_owned", return_value=self.LEASE) as verify, \
                patch.object(guard, "containers", return_value=[row]), \
                patch.object(guard, "docker", side_effect=lambda *args, **kwargs: calls.append((args, kwargs)) or ""):
            self.write_recovery_dotenv(Path(temp.name), expiry=int(self.LEASE))
            guard.cleanup(self.PROJECT, self.TOKEN, recovery_mode=True)
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args, (self.PROJECT, self.TOKEN))
        self.assertEqual(verify.call_args.kwargs["env"]["DOCKER_HOST"], self.DOCKER_ENDPOINT)
        self.assertNotIn("DOCKER_CONTEXT", verify.call_args.kwargs["env"])
        down, options = calls[-1]
        files = tuple(down[index + 1] for index, item in enumerate(down[:-1]) if item == "--file")
        self.assertEqual(files, guard.compose_files(recovery_mode=True))
        self.assertIn("down", down)
        self.assertIn("--volumes", down)
        self.assertEqual(options["env"]["MJOBS_DEV_GUARD_TOKEN"], self.TOKEN)
        self.assertEqual(options["env"]["MJOBS_DEV_GUARD_EXPIRES"], self.LEASE)

    def test_recovery_cleanup_rejects_caller_engine_drift_before_compose(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp.name)), \
                patch.object(guard, "docker") as docker:
            self.write_recovery_dotenv(Path(temp.name), expiry=int(self.LEASE))
            with self.assertRaisesRegex(RuntimeError, "caller engine differs"):
                guard.cleanup(self.PROJECT, self.TOKEN,
                              env={"DOCKER_HOST": "npipe:////./pipe/other"},
                              recovery_mode=True)
        docker.assert_not_called()

    def test_recovery_cleanup_rejects_mismatched_resource_lease_before_down(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(guard, "RECOVERY_ENV_ROOT", Path(temp)), \
                patch.object(guard, "verify_owned", return_value="42"), \
                patch.object(guard, "docker") as docker:
            _, dotenv = self.write_recovery_dotenv(Path(temp))
            with self.assertRaisesRegex(RuntimeError, "observed fixture lease differs"):
                guard.cleanup(self.PROJECT, self.TOKEN, recovery_mode=True)
            self.assertTrue(dotenv.is_file())
        docker.assert_not_called()

    def test_inventory_recovers_recovery_mode_for_expiry_sweep(self):
        with patch.object(guard, "containers", return_value=[
                self.recovery_labelled(), self.recovery_labelled(**{guard.SERVICE_LABEL: "worker"})]):
            rows = guard.inventory()
        self.assertEqual(rows, [{"project": self.PROJECT, "containers": 2, "managed": True,
                                 "expires": self.LEASE, "token": self.TOKEN,
                                 "mode": guard.RECOVERY_MODE}])
        with patch.object(guard, "inventory", return_value=rows), \
                patch.object(guard, "recovery_resource_inventory", return_value=[]), \
                patch.object(guard, "time") as clock, patch.object(guard, "cleanup") as cleanup:
            clock.time.return_value = int(self.LEASE) + 1
            guard.sweep(apply=True)
        cleanup.assert_called_once_with(self.PROJECT, self.TOKEN, env=None,
                                        recovery_mode=True)

    def test_default_inventory_keeps_existing_audit_row_shape(self):
        with patch.object(guard, "containers", return_value=[self.labelled()]):
            rows = guard.inventory()
        self.assertEqual(rows, [{"project": self.PROJECT, "containers": 1,
                                 "managed": True, "expires": self.LEASE,
                                 "token": self.TOKEN}])

    def test_recovery_watchdog_spawn_carries_mode_flag(self):
        output = Mock()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        with patch.object(guard, "RECOVERY_ENV_ROOT", root), \
                patch.object(guard, "ROOT", root), \
                patch("builtins.open", return_value=output) as open_log, \
                patch.object(guard.subprocess, "Popen") as popen:
            self.write_recovery_dotenv(root)
            guard.spawn_watchdog(self.PROJECT, self.TOKEN, 1234567890, recovery_mode=True)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.kwargs["cwd"], root)
        log_dir = root / "outputs" / "dev-fixture-guard"
        self.assertTrue(log_dir.is_dir())
        open_log.assert_called_once_with(log_dir / f"{self.PROJECT}.watchdog.log", "ab")
        output.close.assert_called_once_with()
        self.assertEqual(popen.call_args.args[0][-1], "--recovery")
        self.assertEqual(popen.call_args.kwargs["stdin"], guard.subprocess.DEVNULL)
        self.assertNotIn("OPENAI_API_KEY", popen.call_args.kwargs["env"])
        self.assertNotIn("HTTPS_PROXY", popen.call_args.kwargs["env"])
        self.assertIn("COMPOSE_ENV_FILES", popen.call_args.kwargs["env"])
        self.assertEqual(popen.call_args.kwargs["env"]["DOCKER_HOST"], self.DOCKER_ENDPOINT)
        self.assertNotIn("DOCKER_CONTEXT", popen.call_args.kwargs["env"])

    def test_run_parser_defaults_to_existing_mode_and_accepts_explicit_recovery(self):
        with patch.object(guard, "run", return_value=0) as run:
            self.assertEqual(guard.main(["run", "--", "python", "-c", "pass"]), 0)
            self.assertFalse(run.call_args.args[0].recovery)
            self.assertEqual(guard.main(["run", "--recovery", "--", "python", "-c", "pass"]), 0)
            self.assertTrue(run.call_args.args[0].recovery)

    def test_watchdog_recovery_flag_routes_to_matching_cleanup_mode(self):
        with patch.object(guard.time, "sleep"), patch.object(guard, "cleanup") as cleanup:
            guard.watchdog(self.PROJECT, self.TOKEN, 1, recovery_mode=True)
        cleanup.assert_called_once_with(self.PROJECT, self.TOKEN, env=os.environ,
                                        recovery_mode=True, expected_expiry=1)

    def test_watchdog_cli_parses_explicit_recovery_mode(self):
        with patch.object(guard, "watchdog") as watchdog:
            self.assertEqual(guard.main(["watchdog", self.PROJECT, self.TOKEN,
                                         "1234567890", "--recovery"]), 0)
        watchdog.assert_called_once_with(self.PROJECT, self.TOKEN, 1234567890,
                                         recovery_mode=True)

    def test_exact_image_request_fails_closed_before_inspection_sweep_or_start(self):
        exact = ["--exact-image", "--docker-context", self.DOCKER_CONTEXT,
                 "--docker-endpoint", self.DOCKER_ENDPOINT, "--image-ref", self.IMAGE_REF,
                 "--image-id", self.IMAGE_ID, "--postgres-image-id", "sha256:" + "b" * 64,
                 "--redis-image-id", "sha256:" + "d" * 64]
        with patch.object(guard, "docker") as docker, patch.object(guard, "sweep") as sweep, \
                patch.object(guard, "spawn_watchdog") as watchdog, \
                patch.object(guard.subprocess, "run") as child:
            for options in (exact, [*exact, "--recovery"], [*exact, "--build"],
                            ["--docker-endpoint", self.DOCKER_ENDPOINT],
                            ["--postgres-image-id", self.IMAGE_ID],
                            ["--redis-image-id", self.IMAGE_ID]):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "admission is disabled"):
                    guard.main(["run", *options, "--", "python", "-m", "cli.mock_e2e"])
        docker.assert_not_called()
        sweep.assert_not_called()
        watchdog.assert_not_called()
        child.assert_not_called()

    def test_retired_exact_watchdog_arguments_cannot_trigger_standard_cleanup(self):
        with patch.object(guard, "watchdog") as watchdog, patch.object(guard, "docker") as docker:
            with self.assertRaises(SystemExit) as rejected:
                guard.main(["watchdog", self.PROJECT, self.TOKEN, "1234567890",
                            "--exact-endpoint", self.DOCKER_ENDPOINT, "--exact-digest", "a" * 64])
        self.assertEqual(rejected.exception.code, 2)
        watchdog.assert_not_called()
        docker.assert_not_called()

    def test_standard_sweep_does_not_remove_retired_exact_mode_projects(self):
        exact = self.labelled(**{guard.MODE_LABEL: "exact-image", guard.EXPIRY_LABEL: "1"})
        with patch.object(guard, "containers", return_value=[exact]), \
                patch.object(guard, "recovery_resource_inventory", return_value=[]), \
                patch.object(guard, "cleanup") as cleanup:
            guard.sweep(apply=True)
        cleanup.assert_not_called()

    def test_quota_rejects_existing_live_fixture_including_unmanaged(self):
        args = argparse.Namespace(max_fixtures=1, command=["--", "python", "-c", "pass"])
        with patch.object(guard, "sweep"), \
             patch.object(guard, "sweep_postgres"), \
             patch.object(guard, "docker", side_effect=AssertionError("docker must not run")), \
             patch.object(guard, "running_postgres_count", return_value=0), \
             patch.object(guard, "containers", return_value=[
                 {guard.PROJECT_LABEL: self.PROJECT}]), \
             patch.object(guard, "spawn_watchdog") as watchdog:
            with self.assertRaisesRegex(RuntimeError, "limit reached"):
                guard.run(args)
            watchdog.assert_not_called()

    def test_normal_run_disposes_project_even_when_test_fails(self):
        args = argparse.Namespace(ttl_minutes=60, max_fixtures=1,
                                  port=18741, build=False,
                                  command=["--", "python", "-m", "pytest"])
        child = Mock()
        child.poll.return_value = None
        subprocess_result = Mock(returncode=7)
        with patch.object(guard, "sweep"), \
             patch.object(guard, "containers", return_value=[]), \
             patch.object(guard, "project_resources", return_value={
                 "containers": [], "volumes": [], "networks": []}), \
             patch.object(guard, "spawn_watchdog", return_value=child), \
             patch.object(guard, "docker", return_value=""), \
             patch.object(guard, "cleanup") as cleanup, \
             patch.object(guard.subprocess, "run", return_value=subprocess_result):
            code = guard.run(args)
        self.assertEqual(code, 7)
        cleanup.assert_called_once()
        child.terminate.assert_called_once()

    def test_lease_config_sets_service_limits_and_no_restarts(self):
        yaml = (Path(__file__).resolve().parents[2] /
                "compose.dev-fixture.yml").read_text(encoding="utf-8")
        self.assertIn('restart: "no"', yaml)
        self.assertIn("com.mjobs.dev.guard:", yaml)
        self.assertIn("com.mjobs.dev.expires:", yaml)
        cpu_values = []
        for line in yaml.splitlines():
            if line.strip().startswith("cpus:"):
                cpu_values.append(float(line.split(":", 1)[1].strip()))
        self.assertEqual(len(cpu_values), len(guard.SERVICES))
        self.assertLessEqual(sum(cpu_values), 4.0)

    def test_scheduler_probe_timeout_accounts_for_fixture_cpu_cap(self):
        yaml = guard.OVERRIDE.read_text(encoding="utf-8")
        scheduler = yaml.split("  scheduler:\n", 1)[1].split("  source-worker:\n", 1)[0]
        self.assertIn("cpus: 0.20", scheduler)
        self.assertRegex(scheduler, r"(?m)^      timeout: (?:1[0-9]|20)s$")

    def test_recovery_overlay_changes_only_worker_restart_and_labels_every_resource(self):
        yaml = guard.RECOVERY_OVERRIDE.read_text(encoding="utf-8")
        self.assertIn('restart: "on-failure:1"', yaml)
        self.assertEqual(yaml.count("restart:"), 1)
        self.assertIn('MJOBS_EXTERNAL_SUBMISSIONS_ENABLED: "0"', yaml)
        self.assertIn("source-egress:", yaml)
        self.assertEqual(yaml.count("labels: *recovery-labels"),
                         len(guard.SERVICES) + len(guard.VOLUMES) + len(guard.NETWORKS))
        for service in guard.SERVICES - {"worker"}:
            self.assertIn(f"  {service}:\n", yaml)
            self.assertIn("labels: *recovery-labels", yaml)


class FailedStartCleanupTests(TestCase):
    """Strict cleanup of a fresh project whose ``compose up`` failed before containers."""
    PROJECT = "mjobs-fixture-0123456789ab"
    TOKEN = "b" * 32
    STARTED = 1_800_000_000.0

    class FakeEngine:
        """Minimal stateful Docker double; records every command it receives."""

        def __init__(self, project, started):
            self.project = project
            self.started = started
            self.calls = []
            self.containers = []          # container label dicts for the project
            self.volumes = {}             # name -> row
            self.networks = {}            # name -> row
            self.volume_users = {}        # volume name -> container ids
            self.foreign_volumes = ["otherproject_database"]
            self.fail_on = None

        def stamp(self, offset=1.0):
            moment = datetime.fromtimestamp(self.started + offset, tz=timezone.utc)
            return moment.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")

        def add_volume(self, part, *, name=None, labels=None, created=1.0):
            name = name or f"{self.project}_{part}"
            base = {guard.PROJECT_LABEL: self.project, guard.COMPOSE_VOLUME_LABEL: part}
            self.volumes[name] = {"Name": name, "Labels": base if labels is None else labels,
                                  "CreatedAt": self.stamp(created)}

        def add_network(self, part, *, name=None, labels=None, created=1.0, attached=None):
            name = name or f"{self.project}_{part}"
            base = {guard.PROJECT_LABEL: self.project, guard.COMPOSE_NETWORK_LABEL: part}
            self.networks[name] = {"Name": name, "Labels": base if labels is None else labels,
                                   "Created": self.stamp(created),
                                   "Containers": attached or {}}

        def __call__(self, *args, **kwargs):
            self.calls.append(args)
            if self.fail_on and args[:2] == self.fail_on:
                raise RuntimeError("Docker command failed (1); stderr omitted")
            if args[:2] == ("ps", "-aq"):
                joined = " ".join(args)
                for volume, users in self.volume_users.items():
                    if f"volume={volume}" in joined:
                        return "\n".join(users)
                return "cid-1" if self.containers and "label=" in joined else ""
            if args[:2] in (("volume", "ls"), ("network", "ls")):
                table = self.volumes if args[0] == "volume" else self.networks
                joined = " ".join(args)
                names = [n for n, row in table.items()
                         if row["Labels"].get(guard.PROJECT_LABEL) == self.project
                         or (f"name={self.project}_" in joined and n.startswith(self.project))]
                if args[0] == "volume" and f"name={self.project}_" in joined:
                    names.extend(self.foreign_volumes_matching())
                return "\n".join(dict.fromkeys(names))
            if args[1:2] == ("inspect",) and args[0] in ("volume", "network"):
                table = self.volumes if args[0] == "volume" else self.networks
                return "\n".join(json.dumps(table[n]) for n in args[4:])
            if args[:2] in (("volume", "rm"), ("network", "rm")):
                table = self.volumes if args[0] == "volume" else self.networks
                for name in args[2:]:
                    del table[name]
                return "\n".join(args[2:])
            raise AssertionError(f"unexpected Docker command: {args}")

        def foreign_volumes_matching(self):
            return []

    def engine(self):
        return self.FakeEngine(self.PROJECT, self.STARTED)

    def full_failed_start(self):
        engine = self.engine()
        for part in sorted(guard.VOLUMES):
            engine.add_volume(part)
        return engine

    def run_cleanup(self, engine, project=None, token=None, started=None):
        containers = [engine_row for engine_row in engine.containers]
        with patch.object(guard, "docker", side_effect=engine), \
                patch.object(guard, "containers", return_value=containers):
            return guard.cleanup(project or self.PROJECT, token or self.TOKEN,
                                 failed_start_since=self.STARTED if started is None else started)

    def removed(self, engine):
        return [args for args in engine.calls if args[1:2] == ("rm",)]

    def test_removes_only_strict_compose_volumes_after_failed_up(self):
        engine = self.full_failed_start()
        self.run_cleanup(engine)
        self.assertEqual(engine.volumes, {})
        removed = self.removed(engine)
        self.assertEqual([args[0] for args in removed], ["volume"])
        self.assertEqual(set(removed[0][2:]),
                         {f"{self.PROJECT}_{part}" for part in guard.VOLUMES})
        # never a Compose down, container removal or broad prune
        for args in engine.calls:
            self.assertNotIn("prune", args)
            self.assertNotIn("down", args)
            self.assertNotEqual(args[:2], ("rm", "-f"))

    def test_removes_this_projects_unattached_networks_too(self):
        engine = self.full_failed_start()
        engine.add_network("private")
        engine.add_network("ui")
        self.run_cleanup(engine)
        self.assertEqual((engine.volumes, engine.networks), ({}, {}))
        self.assertEqual({args[0] for args in self.removed(engine)}, {"volume", "network"})

    def test_nothing_created_is_a_noop_without_any_removal(self):
        engine = self.engine()
        self.run_cleanup(engine)
        self.assertEqual(self.removed(engine), [])

    def test_denies_when_any_container_exists_and_uses_normal_ownership_path(self):
        engine = self.full_failed_start()
        engine.containers = [{guard.PROJECT_LABEL: self.PROJECT, guard.TOKEN_LABEL: "c" * 32,
                              guard.SERVICE_LABEL: "api", guard.EXPIRY_LABEL: "9"}]
        with self.assertRaisesRegex(RuntimeError, "unowned container"):
            self.run_cleanup(engine)
        self.assertEqual(self.removed(engine), [])
        with patch.object(guard, "containers", return_value=engine.containers), \
                self.assertRaisesRegex(RuntimeError, "project has containers"):
            guard.cleanup_failed_start(self.PROJECT, self.TOKEN, self.STARTED)

    def test_denies_non_fixture_or_live_project_names_before_docker(self):
        for project in ("mjobs-micro", "mjobs", "mjobs-personal", "mjobs-fixture-ABCDEF012345",
                        "mjobs-fixture-0123456789", "mjobs-fixture-0123456789abc",
                        "mjobs-fixture-native293-01"):
            with self.subTest(project=project), patch.object(guard, "docker") as docker, \
                    patch.object(guard, "containers") as containers:
                with self.assertRaises(ValueError):
                    guard.cleanup(project, self.TOKEN, failed_start_since=self.STARTED)
                docker.assert_not_called()
                containers.assert_not_called()

    def test_denies_malformed_token_or_missing_start_time_before_docker(self):
        with patch.object(guard, "docker") as docker, patch.object(guard, "containers", return_value=[]):
            with self.assertRaises(ValueError):
                guard.cleanup_failed_start(self.PROJECT, "not-a-token", self.STARTED)
            for bad in (None, "now", True):
                with self.assertRaises(ValueError):
                    guard.cleanup_failed_start(self.PROJECT, self.TOKEN, bad)
            docker.assert_not_called()

    def test_denies_resource_with_unexpected_name_or_part_label(self):
        cases = {
            "unknown part": lambda e: e.add_volume("secrets"),
            "name does not match part label": lambda e: e.add_volume(
                "database", name=f"{self.PROJECT}_queue"),
            "foreign project label": lambda e: e.add_volume(
                "documents", labels={guard.PROJECT_LABEL: "mjobs-micro",
                                     guard.COMPOSE_VOLUME_LABEL: "documents"}),
            "missing compose resource label": lambda e: e.add_volume(
                "documents", labels={guard.PROJECT_LABEL: self.PROJECT}),
            "different guard token": lambda e: e.add_volume(
                "documents", labels={guard.PROJECT_LABEL: self.PROJECT,
                                     guard.COMPOSE_VOLUME_LABEL: "documents",
                                     guard.TOKEN_LABEL: "c" * 32}),
            "unexpected network": lambda e: e.add_network("host"),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                engine = self.engine()
                engine.add_volume("queue")
                mutate(engine)
                with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                    self.run_cleanup(engine)
                self.assertEqual(self.removed(engine), [])
                self.assertIn(f"{self.PROJECT}_queue", engine.volumes)

    def test_matching_guard_token_label_is_accepted(self):
        engine = self.engine()
        engine.add_volume("documents", labels={
            guard.PROJECT_LABEL: self.PROJECT, guard.COMPOSE_VOLUME_LABEL: "documents",
            guard.TOKEN_LABEL: self.TOKEN})
        self.run_cleanup(engine)
        self.assertEqual(engine.volumes, {})

    def test_denies_preexisting_or_unparseable_resource_age(self):
        for label, created in (("before this run", -3600.0), ("just outside skew", -6.0)):
            with self.subTest(label):
                engine = self.engine()
                engine.add_volume("queue", created=created)
                with self.assertRaisesRegex(RuntimeError, "not created by this run"):
                    self.run_cleanup(engine)
                self.assertEqual(self.removed(engine), [])
        engine = self.engine()
        engine.add_volume("queue")
        engine.volumes[f"{self.PROJECT}_queue"]["CreatedAt"] = "not-a-time"
        with self.assertRaisesRegex(RuntimeError, "not created by this run"):
            self.run_cleanup(engine)
        engine = self.engine()
        engine.add_volume("queue", created=-guard.FAILED_START_CLOCK_SLACK_SECONDS + 0.5)
        self.run_cleanup(engine)
        self.assertEqual(engine.volumes, {})

    def test_denies_volume_or_network_attached_to_any_container(self):
        engine = self.full_failed_start()
        engine.volume_users[f"{self.PROJECT}_queue"] = ["someone-elses-container"]
        with self.assertRaisesRegex(RuntimeError, "volume is attached"):
            self.run_cleanup(engine)
        self.assertEqual(self.removed(engine), [])
        engine = self.full_failed_start()
        engine.add_network("private", attached={"abc": {"Name": "stranger"}})
        with self.assertRaisesRegex(RuntimeError, "network has attached containers"):
            self.run_cleanup(engine)
        self.assertEqual(self.removed(engine), [])

    def test_unrelated_resources_are_never_listed_or_removed(self):
        engine = self.full_failed_start()
        other = "mjobs-fixture-ffffffffffff"
        for name in ("database", "queue"):
            engine.volumes[f"{other}_{name}"] = {
                "Name": f"{other}_{name}", "CreatedAt": engine.stamp(),
                "Labels": {guard.PROJECT_LABEL: other, guard.COMPOSE_VOLUME_LABEL: name}}
        engine.volumes["mjobs-micro_database"] = {
            "Name": "mjobs-micro_database", "CreatedAt": engine.stamp(),
            "Labels": {guard.PROJECT_LABEL: "mjobs-micro",
                       guard.COMPOSE_VOLUME_LABEL: "database"}}
        self.run_cleanup(engine)
        self.assertEqual(set(engine.volumes), {f"{other}_database", f"{other}_queue",
                                               "mjobs-micro_database"})

    def test_name_prefix_match_with_foreign_label_fails_closed(self):
        engine = self.full_failed_start()
        engine.volumes[f"{self.PROJECT}_stray"] = {
            "Name": f"{self.PROJECT}_stray", "Labels": {"owner": "someone"},
            "CreatedAt": engine.stamp()}
        with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
            self.run_cleanup(engine)
        self.assertEqual(self.removed(engine), [])

    def test_residual_resource_after_removal_is_reported_not_claimed_clean(self):
        engine = self.full_failed_start()
        with patch.object(guard, "project_resources", return_value={
                "containers": [], "volumes": ["left"], "networks": []}):
            with self.assertRaisesRegex(RuntimeError, "not proven"):
                self.run_cleanup(engine)

    def test_recovery_mode_cannot_use_failed_start_path(self):
        with patch.object(guard, "docker") as docker:
            with self.assertRaises(ValueError):
                guard.cleanup(self.PROJECT, self.TOKEN, recovery_mode=True,
                              failed_start_since=self.STARTED)
            docker.assert_not_called()

    def test_default_cleanup_without_failed_start_still_requires_container_ownership(self):
        with patch.object(guard, "containers", return_value=[]), \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "No labelled containers"):
                guard.cleanup(self.PROJECT, self.TOKEN)
            docker.assert_not_called()

    def test_docker_timestamp_parser_handles_nanoseconds_offsets_and_garbage(self):
        epoch = datetime(2026, 12, 20, 7, 41, 58, tzinfo=timezone.utc).timestamp()
        self.assertEqual(guard.docker_timestamp_epoch("2026-12-20T07:41:58Z"), epoch)
        self.assertAlmostEqual(
            guard.docker_timestamp_epoch("2026-12-20T07:41:58.987654321Z"), epoch + 0.987654)
        self.assertEqual(guard.docker_timestamp_epoch("2026-12-20T09:41:58+02:00"), epoch)
        self.assertEqual(guard.docker_timestamp_epoch("2026-12-20 07:41:58 +0000"), epoch)
        for bad in (None, 5, "", "yesterday", "2026-13-40T99:00:00Z"):
            self.assertIsNone(guard.docker_timestamp_epoch(bad))

    def test_run_passes_failed_start_time_only_when_up_failed(self):
        def run_with(up_error):
            args = argparse.Namespace(ttl_minutes=60, max_fixtures=1, port=18741, build=False,
                                      command=["--", "python", "-c", "pass"])
            child = Mock()
            child.poll.return_value = None

            def fake_docker(*a, **kw):
                if "up" in a and up_error:
                    raise RuntimeError("Docker command failed (1); stderr omitted")
                return ""
            with patch.object(guard, "sweep"), patch.object(guard, "sweep_postgres"), \
                    patch.object(guard, "containers", return_value=[]), \
                    patch.object(guard, "project_resources", return_value={
                        "containers": [], "volumes": [], "networks": []}), \
                    patch.object(guard, "spawn_watchdog", return_value=child), \
                    patch.object(guard, "docker", side_effect=fake_docker), \
                    patch.object(guard, "emit_startup_health_diagnostics"), \
                    patch.object(guard, "cleanup") as cleanup, \
                    patch.object(guard.subprocess, "run", return_value=Mock(returncode=0)):
                try:
                    guard.run(args)
                except RuntimeError:
                    pass
            return cleanup.call_args.kwargs
        self.assertIsInstance(run_with(True)["failed_start_since"], float)
        self.assertIsNone(run_with(False)["failed_start_since"])

    def test_address_pool_exhaustion_is_classified_without_echoing_stderr(self):
        secret = "DOCKER-STDERR-SECRET"
        stderr = ("failed to create network: Error response from daemon: all predefined "
                  f"address pools have been fully subnetted {secret}")
        with patch.object(guard.subprocess, "run", return_value=Mock(returncode=1, stderr=stderr)):
            with self.assertRaises(RuntimeError) as error:
                guard.docker("compose", "up")
        self.assertIn("cause=docker-address-pools-exhausted", str(error.exception))
        self.assertNotIn(secret, str(error.exception))
        with patch.object(guard.subprocess, "run", return_value=Mock(returncode=1, stderr="boom")):
            with self.assertRaisesRegex(RuntimeError, r"^Docker command failed \(1\); stderr omitted$"):
                guard.docker("compose", "up")


class PostgresFailureStateTests(TestCase):
    PROJECT = "mjobs-fixture-012345abcdef"
    TOKEN = "a" * 32
    EXPIRY = "9999999999"
    CONTAINER_ID = "b" * 64

    def owned_row(self, *, restart_count=None, **state):
        return {
            "Name": f"/{self.PROJECT}",
            "Id": self.CONTAINER_ID,
            "Image": guard.POSTGRES_IMAGE_ID,
            "Config": {"Env": ["STATE-ENV-SECRET"], "Labels": {
                guard.TOKEN_LABEL: self.TOKEN,
                guard.POSTGRES_PROFILE_LABEL: guard.POSTGRES_PROFILE,
                guard.EXPIRY_LABEL: self.EXPIRY,
            }},
            "State": state,
            "RestartCount": restart_count,
            "Path": "STATE-PATH-SECRET",
            "Args": ["STATE-ARG-SECRET"],
            "Error": "STATE-ERROR-SECRET",
            "Mounts": [],
        }

    def test_summary_is_typed_allowlisted_and_normalizes_utc(self):
        secret = "STATE-FREE-TEXT-SECRET"
        state = guard.postgres_failure_state(self.owned_row(
            Status="exited", OOMKilled=True, ExitCode=137, restart_count=2,
            StartedAt="2026-12-20T09:41:58+02:00",
            FinishedAt="2026-12-20T09:42:01.987654321Z", Error=secret,
            Env=[secret], Args=[secret], Path=secret))
        receipt = state.receipt()
        self.assertEqual(receipt["status"], "exited")
        self.assertIs(receipt["oom_killed"], True)
        self.assertEqual(receipt["exit_code"], 137)
        self.assertEqual(receipt["restart_count"], 2)
        self.assertEqual(receipt["started_at_utc"], "2026-12-20T07:41:58.000000Z")
        self.assertEqual(receipt["finished_at_utc"], "2026-12-20T09:42:01.987654Z")
        serialized = json.dumps(receipt)
        for private_value in (secret, "STATE-ENV-SECRET", "STATE-PATH-SECRET",
                              "STATE-ARG-SECRET", "STATE-ERROR-SECRET"):
            self.assertNotIn(private_value, serialized)

    def test_malformed_state_values_are_omitted_or_fixed_unknown(self):
        receipt = guard.postgres_failure_state(self.owned_row(
            Status="unexpected-free-text", OOMKilled="true", ExitCode=True,
            RestartCount=99, restart_count=-1,
            StartedAt="0001-01-01T00:00:00+99:99",
            FinishedAt="0001-01-01T00:00:00Z",
            Error="MALFORMED-STATE-SECRET")).receipt()
        self.assertEqual(receipt, {"status": "unknown"})
        self.assertNotIn("MALFORMED-STATE-SECRET", json.dumps(receipt))

    def test_restart_count_uses_bounded_top_level_integer_only(self):
        for value in (0, 2**31 - 1):
            with self.subTest(value=value):
                row = self.owned_row(restart_count=value, RestartCount=99)
                self.assertEqual(
                    guard.postgres_failure_state(row).receipt()["restart_count"], value)
        for value in (-1, 2**31, True, "2", None):
            with self.subTest(value=value):
                row = self.owned_row(restart_count=value, RestartCount=99)
                self.assertNotIn(
                    "restart_count", guard.postgres_failure_state(row).receipt())

    def test_cleanup_captures_only_after_exact_ownership_and_before_removal(self):
        row = self.owned_row(Status="exited", OOMKilled=False, ExitCode=23,
                             restart_count=0, StartedAt="2026-12-20T07:41:58Z")
        inventory = Mock(side_effect=[[row], []])
        captured = []

        def fake_docker(*args, **kwargs):
            self.assertEqual(args[:3], ("rm", "--force", "--volumes"))
            self.assertEqual(args[3:], (self.CONTAINER_ID,))
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0].receipt()["exit_code"], 23)
            self.assertEqual(captured[0].receipt()["restart_count"], 0)
            return ""

        with patch.object(guard, "postgres_inventory", inventory), \
                patch.object(guard, "docker", side_effect=fake_docker) as docker:
            guard.cleanup_postgres(self.PROJECT, self.TOKEN, container_id=self.CONTAINER_ID,
                                   expected_expiry=self.EXPIRY, failure_state=captured)
        self.assertEqual(inventory.call_count, 2)
        self.assertEqual(docker.call_count, 1)

    def test_ownership_mismatch_neither_captures_state_nor_removes(self):
        row = self.owned_row(Status="exited", ExitCode=91)
        row["Image"] = "sha256:" + "c" * 64
        captured = []
        with patch.object(guard, "postgres_inventory", return_value=[row]), \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN,
                                       container_id=self.CONTAINER_ID,
                                       expected_expiry=self.EXPIRY,
                                       failure_state=captured)
        self.assertEqual(captured, [])
        docker.assert_not_called()

    def test_cleanup_refuses_wrong_exact_id_without_capture_or_removal(self):
        row = self.owned_row(Status="exited", ExitCode=42)
        captured = []
        with patch.object(guard, "postgres_inventory", return_value=[row]), \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN,
                                       container_id="d" * 64,
                                       expected_expiry=self.EXPIRY,
                                       failure_state=captured)
        self.assertEqual(captured, [])
        docker.assert_not_called()

    def test_name_profile_and_id_mismatches_refuse_without_capture_or_removal(self):
        mutations = {
            "name": lambda row: row.update(Name="/other"),
            "profile": lambda row: row["Config"]["Labels"].update(
                {guard.POSTGRES_PROFILE_LABEL: "other"}),
            "malformed_id": lambda row: row.update(Id="not-a-container-id"),
        }
        for label, mutate in mutations.items():
            with self.subTest(mutation=label):
                row = self.owned_row(Status="exited", ExitCode=42)
                mutate(row)
                captured = []
                with patch.object(guard, "postgres_inventory", return_value=[row]), \
                        patch.object(guard, "docker") as docker:
                    with self.assertRaisesRegex(RuntimeError, "ownership mismatch"):
                        guard.cleanup_postgres(self.PROJECT, self.TOKEN,
                                               container_id=self.CONTAINER_ID,
                                               expected_expiry=self.EXPIRY,
                                               failure_state=captured)
                self.assertEqual(captured, [])
                docker.assert_not_called()

    def test_lease_mismatch_refuses_without_capture_or_removal(self):
        row = self.owned_row(Status="exited", ExitCode=42)
        captured = []
        with patch.object(guard, "postgres_inventory", return_value=[row]), \
                patch.object(guard, "docker") as docker:
            with self.assertRaisesRegex(RuntimeError, "ambiguous PostgreSQL fixture lease"):
                guard.cleanup_postgres(self.PROJECT, self.TOKEN,
                                       container_id=self.CONTAINER_ID,
                                       expected_expiry=str(int(self.EXPIRY) + 1),
                                       failure_state=captured)
        self.assertEqual(captured, [])
        docker.assert_not_called()

    def test_absent_or_malformed_state_is_typed_without_free_text(self):
        self.assertEqual(guard.postgres_failure_state(None).receipt(),
                         {"status": "unknown"})
        self.assertEqual(guard.postgres_failure_state({"State": "text"}).receipt(),
                         {"status": "unknown"})
        receipt = guard.postgres_failure_state({
            "State": {
                "Status": "exited",
                "OOMKilled": 1,
                "ExitCode": 256,
                "RestartCount": 2**31,
                "StartedAt": "2026-12-20T09:41:58.123456789+02:00",
                "FinishedAt": "1969-12-31T23:59:59Z",
                "Error": "MALFORMED-STATE-SECRET",
            }
        }).receipt()
        self.assertEqual(receipt, {
            "status": "exited",
            "started_at_utc": "2026-12-20T07:41:58.123456Z",
        })
        self.assertNotIn("MALFORMED-STATE-SECRET", json.dumps(receipt))

    def test_cleanup_capture_serializes_only_allowlisted_fields(self):
        row = self.owned_row(
            Status="exited", OOMKilled=False, ExitCode=23, RestartCount=99,
            restart_count=1,
            Error="STATE-ERROR-SECRET", Env=["STATE-ENV-SECRET"],
            Args=["STATE-ARG-SECRET"], Path="STATE-PATH-SECRET")
        captured = []
        with patch.object(guard, "postgres_inventory", side_effect=[[row], []]), \
                patch.object(guard, "docker", return_value="") as docker:
            guard.cleanup_postgres(self.PROJECT, self.TOKEN,
                                   container_id=self.CONTAINER_ID,
                                   expected_expiry=self.EXPIRY,
                                   failure_state=captured)
        self.assertEqual(len(captured), 1)
        receipt = captured[0].receipt()
        self.assertEqual(set(receipt),
                         {"status", "oom_killed", "exit_code", "restart_count"})
        self.assertEqual(receipt["restart_count"], 1)
        serialized = json.dumps(receipt)
        for secret in ("STATE-ERROR-SECRET", "STATE-ENV-SECRET",
                       "STATE-ARG-SECRET", "STATE-PATH-SECRET"):
            self.assertNotIn(secret, serialized)
        docker.assert_called_once_with("rm", "--force", "--volumes",
                                       self.CONTAINER_ID, env=None, timeout=120)

    def run_postgres_with_child_outcome(self, *, returncode=None, exception=None,
                                        expect_failure=True):
        args = argparse.Namespace(build=False, recovery=False, exact_image=False, port=None,
                                  ttl_minutes=10, max_fixtures=1)
        watchdog = Mock()
        watchdog.poll.return_value = 1
        sample = guard.PostgresFailureState(
            guard.PostgresContainerStatus.EXITED, oom_killed=False, exit_code=23,
            restart_count=0)

        def cleanup(*_args, failure_state=None, **_kwargs):
            if expect_failure:
                self.assertIsNotNone(failure_state)
                failure_state.append(sample)
            else:
                self.assertIsNone(failure_state)

        child = (patch.object(guard.subprocess, "run", side_effect=exception)
                 if exception is not None else
                 patch.object(guard.subprocess, "run", return_value=Mock(returncode=returncode)))
        with patch.object(guard, "postgres_docker_environment", return_value={}), \
                patch.object(guard, "postgres_image_id", return_value=guard.POSTGRES_IMAGE_ID), \
                patch.object(guard, "sweep_postgres"), \
                patch.object(guard, "global_running_fixture_count", return_value=0), \
                patch.object(guard.secrets, "token_hex", side_effect=("012345abcdef", self.TOKEN)), \
                patch.object(guard, "postgres_create_arguments", return_value=("create",)), \
                patch.object(guard, "spawn_watchdog", return_value=watchdog), \
                patch.object(guard, "docker", return_value=self.CONTAINER_ID), \
                patch.object(guard, "wait_postgres_ready"), \
                patch.object(guard, "postgres_host_port", return_value=43123), \
                patch.object(guard, "postgres_child_environment", return_value={}), \
                patch.object(guard, "cleanup_postgres", side_effect=cleanup), \
                child, \
                patch.object(guard, "print", create=True) as print_mock:
            result = guard.run_postgres(args, ["python", "-m", "synthetic-child"])
        return result, print_mock.call_args_list

    def test_run_preserves_child_failure_code_and_emits_bounded_state(self):
        result, calls = self.run_postgres_with_child_outcome(returncode=23)
        self.assertEqual(result, 23)
        emitted = " ".join(str(call.args) for call in calls)
        self.assertIn("PostgreSQL fixture failure state", emitted)
        self.assertIn('"exit_code":23', emitted)
        self.assertNotIn("STATE-ERROR-SECRET", emitted)

    def test_run_failed_child_emits_only_allowlisted_state_through_real_cleanup(self):
        args = argparse.Namespace(build=False, recovery=False, exact_image=False, port=None,
                                  ttl_minutes=10, max_fixtures=1)
        watchdog = Mock()
        watchdog.poll.return_value = None
        row = self.owned_row(
            Status="exited", OOMKilled=False, ExitCode=23, RestartCount=99,
            restart_count=3, StartedAt="2026-12-20T07:41:58Z",
            FinishedAt="2026-12-20T07:42:03.123456789Z",
            Error="STATE-ERROR-SECRET", Env=["STATE-ENV-SECRET"],
            Args=["STATE-ARG-SECRET"], Path="STATE-PATH-SECRET")
        removed = []

        def fake_docker(*args, **kwargs):
            if args[:1] == ("create",):
                return self.CONTAINER_ID
            if args[:1] == ("rm",):
                removed.append(args)
                return ""
            return ""

        with patch.object(guard, "postgres_docker_environment", return_value={}), \
                patch.object(guard, "postgres_image_id", return_value=guard.POSTGRES_IMAGE_ID), \
                patch.object(guard, "sweep_postgres"), \
                patch.object(guard, "global_running_fixture_count", return_value=0), \
                patch.object(guard.time, "time", return_value=int(self.EXPIRY) - 600), \
                patch.object(guard.secrets, "token_hex", side_effect=("012345abcdef", self.TOKEN)), \
                patch.object(guard, "postgres_create_arguments", return_value=("create",)), \
                patch.object(guard, "spawn_watchdog", return_value=watchdog), \
                patch.object(guard, "docker", side_effect=fake_docker), \
                patch.object(guard, "wait_postgres_ready"), \
                patch.object(guard, "postgres_host_port", return_value=43123), \
                patch.object(guard, "postgres_child_environment", return_value={}), \
                patch.object(guard, "postgres_inventory", side_effect=[[row], []]), \
                patch.object(guard.subprocess, "run", return_value=Mock(returncode=23)), \
                patch.object(guard, "print", create=True) as print_mock:
            result = guard.run_postgres(args, ["python", "-m", "synthetic-child"])
        self.assertEqual(result, 23)
        self.assertEqual(removed, [("rm", "--force", "--volumes", self.CONTAINER_ID)])
        watchdog.terminate.assert_called_once()
        lines = [str(call.args[0]) for call in print_mock.call_args_list]
        state_line = next(line for line in lines
                          if line.startswith("PostgreSQL fixture failure state "))
        payload = json.loads(state_line.removeprefix("PostgreSQL fixture failure state "))
        self.assertEqual(payload, {
            "status": "exited",
            "oom_killed": False,
            "exit_code": 23,
            "restart_count": 3,
            "started_at_utc": "2026-12-20T07:41:58.000000Z",
            "finished_at_utc": "2026-12-20T07:42:03.123456Z",
        })
        for secret in ("STATE-ERROR-SECRET", "STATE-ENV-SECRET",
                       "STATE-ARG-SECRET", "STATE-PATH-SECRET"):
            self.assertNotIn(secret, state_line)

    def test_run_success_passes_no_failure_state_and_emits_nothing(self):
        result, calls = self.run_postgres_with_child_outcome(
            returncode=0, expect_failure=False)
        self.assertEqual(result, 0)
        emitted = " ".join(str(call.args) for call in calls)
        self.assertNotIn("PostgreSQL fixture failure state", emitted)

    def test_run_ownership_refusal_is_manual_review_without_state_emission(self):
        args = argparse.Namespace(build=False, recovery=False, exact_image=False, port=None,
                                  ttl_minutes=10, max_fixtures=1)
        watchdog = Mock()
        watchdog.poll.return_value = 1
        row = self.owned_row(Status="exited", ExitCode=23)
        row["Image"] = "sha256:" + "c" * 64
        with patch.object(guard, "postgres_docker_environment", return_value={}), \
                patch.object(guard, "postgres_image_id", return_value=guard.POSTGRES_IMAGE_ID), \
                patch.object(guard, "sweep_postgres"), \
                patch.object(guard, "global_running_fixture_count", return_value=0), \
                patch.object(guard.secrets, "token_hex", side_effect=("012345abcdef", self.TOKEN)), \
                patch.object(guard, "postgres_create_arguments", return_value=("create",)), \
                patch.object(guard, "spawn_watchdog", return_value=watchdog), \
                patch.object(guard, "docker", return_value=self.CONTAINER_ID) as docker, \
                patch.object(guard, "wait_postgres_ready"), \
                patch.object(guard, "postgres_host_port", return_value=43123), \
                patch.object(guard, "postgres_child_environment", return_value={}), \
                patch.object(guard, "postgres_inventory", return_value=[row]), \
                patch.object(guard.subprocess, "run", return_value=Mock(returncode=23)), \
                patch.object(guard, "print", create=True) as print_mock:
            with self.assertRaises(guard.ManualReviewRequired) as caught:
                guard.run_postgres(args, ["python", "-m", "synthetic-child"])
        text = str(caught.exception)
        self.assertIn("MANUAL_REVIEW_REQUIRED", text)
        self.assertIn(self.CONTAINER_ID, text)
        self.assertIn("ownership mismatch", text)
        self.assertEqual(guard.fail_closed_exit_status(caught.exception), 3)
        emitted = " ".join(str(call.args) for call in print_mock.call_args_list)
        self.assertNotIn("PostgreSQL fixture failure state", emitted)
        self.assertFalse(any(call.args[:1] == ("rm",) for call in docker.call_args_list))
        watchdog.terminate.assert_not_called()

    def test_run_preserves_timeout_and_interrupt_status_codes(self):
        outcomes = (
            (guard.subprocess.TimeoutExpired(["python", "-m", "synthetic-child"], 600),
             guard.POSTGRES_EXIT_TIMEOUT),
            (KeyboardInterrupt(), guard.POSTGRES_EXIT_INTERRUPTED),
        )
        for exception, expected in outcomes:
            with self.subTest(outcome=type(exception).__name__):
                result, calls = self.run_postgres_with_child_outcome(exception=exception)
                self.assertEqual(result, expected)
                emitted = " ".join(str(call.args) for call in calls)
                self.assertIn("PostgreSQL fixture failure state", emitted)
                self.assertNotIn("STATE-ERROR-SECRET", emitted)
