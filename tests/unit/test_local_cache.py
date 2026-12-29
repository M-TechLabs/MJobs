from pathlib import Path
import contextlib
import io
import json
import tempfile
import unittest
from unittest import mock

import yaml

from tools.dev import local_cache

ROOT = Path(__file__).resolve().parents[2]
LOCAL_CACHE = ROOT / "ops" / "local-cache"


def _env_example() -> dict[str, str]:
    values = {}
    for raw in (LOCAL_CACHE / "cache.env.example").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    return values


class LocalCacheConfigTests(unittest.TestCase):
    def test_compose_pins_images_and_publishes_no_host_ports(self):
        compose = yaml.safe_load((LOCAL_CACHE / "compose.yml").read_text(encoding="utf-8"))
        services = compose["services"]
        self.assertEqual(set(services), {"docker-mirror", "layer-cache-backend", "layer-cache-ro"})
        for name, service in services.items():
            image = service["image"]
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$", name)
            self.assertNotIn(":latest", image, name)
            self.assertNotIn("ports", service, name)
            self.assertEqual(service.get("network_mode"), None, name)
            self.assertEqual(service.get("privileged"), None, name)

    def test_compose_network_membership_isolates_writable_backend(self):
        compose = yaml.safe_load((LOCAL_CACHE / "compose.yml").read_text(encoding="utf-8"))
        services = compose["services"]
        self.assertEqual(set(services["docker-mirror"]["networks"]), {"runners"})
        self.assertEqual(
            set(services["layer-cache-ro"]["networks"]),
            {"runners", "cache-internal"},
        )
        self.assertEqual(set(services["layer-cache-backend"]["networks"]), {"cache-internal"})
        networks = compose["networks"]
        self.assertTrue(networks["runners"]["external"])
        self.assertEqual(
            networks["runners"]["name"],
            "${MJOBS_RUNNERS_NETWORK:-mjobs-main-integration-runners}",
        )
        self.assertEqual(networks["cache-internal"]["name"], "mjobs-local-cache-internal")
        self.assertEqual(
            networks["cache-internal"]["ipam"]["config"][0]["subnet"],
            "${MJOBS_CACHE_SUBNET:-172.16.250.0/24}",
        )
        for name, service in services.items():
            for volume in service.get("volumes", []):
                if volume.get("target") == "/var/lib/registry":
                    self.assertTrue(
                        volume["source"].startswith("${MJOBS_CACHE_ROOT:-E:/MJobs/local-cache}/"),
                        name,
                    )
                if volume.get("target") in {
                    "/etc/distribution/config.yml",
                    "/etc/nginx/conf.d/default.conf",
                }:
                    self.assertTrue(
                        volume["source"].startswith(
                            "${MJOBS_CACHE_ROOT:-E:/MJobs/local-cache}/config/"
                        ),
                        name,
                    )

    def test_registry_configs_keep_mirror_and_writable_backend_separate(self):
        mirror = yaml.safe_load((LOCAL_CACHE / "registry-mirror.yml").read_text(encoding="utf-8"))
        self.assertEqual(mirror["proxy"]["remoteurl"], "https://registry-1.docker.io")
        self.assertFalse(mirror["storage"]["delete"]["enabled"])
        self.assertEqual(mirror["http"]["addr"], ":5000")
        self.assertNotIn("auth", mirror)
        layers = yaml.safe_load(
            (LOCAL_CACHE / "registry-layer-cache.yml").read_text(encoding="utf-8")
        )
        self.assertFalse(layers["storage"]["delete"]["enabled"])
        self.assertNotIn("proxy", layers)
        self.assertEqual(layers["http"]["addr"], ":5000")
        self.assertNotIn("auth", layers)

    def test_readonly_nginx_refuses_writes_and_only_proxies_to_backend(self):
        text = (LOCAL_CACHE / "nginx-readonly.conf").read_text(encoding="utf-8")
        self.assertIn("if ($request_method !~ ^(GET|HEAD)$)", text)
        self.assertIn("return 403;", text)
        self.assertIn("set $layer_cache_backend http://mjobs-layer-cache-backend:5000;", text)
        proxy_lines = [line.strip() for line in text.splitlines() if "proxy_pass" in line]
        self.assertEqual(proxy_lines, ["proxy_pass $layer_cache_backend$request_uri;"])
        self.assertIn("listen 5000;", text)
        self.assertNotIn("listen 80", text)
        self.assertNotIn("allow all", text.lower())

    def test_env_example_matches_defaults_and_has_no_secrets(self):
        values = _env_example()
        self.assertEqual(values["MJOBS_CACHE_ROOT"], "E:/MJobs/local-cache")
        self.assertEqual(values["MJOBS_CACHE_SIZE_GB"], "60")
        self.assertEqual(values["MJOBS_RUNNERS_NETWORK"], "mjobs-main-integration-runners")
        self.assertNotIn("MJOBS_CACHE_WRITE_PORT", values)
        self.assertEqual(values["MJOBS_DOCKER_MIRROR_HOST"], "mjobs-docker-mirror")
        self.assertEqual(values["MJOBS_LAYER_CACHE_HOST"], "mjobs-layer-cache")
        lowered = "\n".join(f"{key}={value}" for key, value in values.items()).lower()
        for word in ("password", "secret", "token", "key=", "credential"):
            self.assertNotIn(word, lowered)

    def test_builder_daemon_allows_only_the_private_layer_cache_write_door(self):
        builder = json.loads((LOCAL_CACHE / "builder-daemon.json").read_text(encoding="utf-8"))
        self.assertEqual(
            builder,
            {"insecure-registries": ["mjobs-layer-cache-backend:5000"]},
        )
        buildkit = (LOCAL_CACHE / "buildkitd.toml").read_text(encoding="utf-8")
        self.assertIn('[registry."mjobs-layer-cache-backend:5000"]', buildkit)
        self.assertIn("http = true", buildkit)
        self.assertIn("insecure = true", buildkit)
        self.assertNotIn("docker.io", buildkit)

    def test_devcontainer_base_image_and_cache_references(self):
        image = local_cache.devcontainer_base_image(ROOT)
        self.assertEqual(image, "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm")
        write_ref, read_ref = local_cache.cache_references(
            image,
            "mjobs-layer-cache-backend:5000",
            "mjobs-layer-cache:5000",
        )
        self.assertEqual(
            write_ref,
            "mjobs-layer-cache-backend:5000/mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
        )
        self.assertEqual(
            read_ref,
            "mjobs-layer-cache:5000/mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
        )
        self.assertEqual(
            local_cache.split_image_reference("postgres:17"), ("postgres", "17")
        )
        self.assertEqual(
            local_cache.split_image_reference("localhost:5000/mjobs/app"),
            ("localhost:5000/mjobs/app", "latest"),
        )
        with tempfile.TemporaryDirectory() as directory:
            dockerfile = Path(directory, ".devcontainer", "Dockerfile")
            dockerfile.parent.mkdir(parents=True)
            dockerfile.write_text("FROM ubuntu:24.04\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                local_cache.devcontainer_base_image(Path(directory))

    def test_devcontainer_base_image_validates_complete_image_reference(self):
        valid = {
            "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm":
                "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
            "MCR.Microsoft.COM/devcontainers/python:1":
                "mcr.microsoft.com/devcontainers/python:1",
            "mcr.microsoft.com/devcontainers/base@sha256:" + "a" * 64:
                "mcr.microsoft.com/devcontainers/base@sha256:" + "a" * 64,
            "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm@sha256:" + "b" * 64:
                "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm@sha256:" + "b" * 64,
        }
        invalid = (
            "ubuntu:24.04",
            "mcr.microsoft.com.evil.example/devcontainers/python:1",
            "https://mcr.microsoft.com/devcontainers/python:1",
            "mcr.microsoft.com@evil.example/devcontainers/python:1",
            "user@mcr.microsoft.com/devcontainers/python:1",
            "mcr.microsoft.com:443/devcontainers/python:1",
            "mcr.microsoft.com/devcontainers/python:1?x=1",
            "mcr.microsoft.com/devcontainers/python:1#frag",
            "mcr.microsoft.com/",
            "mcr.microsoft.com/devcontainers//python:1",
            "mcr.microsoft.com/devcontainers/../python:1",
            "mcr.microsoft.com/devcontainers/python:",
            "mcr.microsoft.com/devcontainers/python:bad:tag",
            "mcr.microsoft.com/devcontainers/python@sha256:short",
            "mcr.microsoft.com/devcontainers/python@sha256:" + "g" * 64,
            "mcr.microsoft.com/DevContainers/python:1",
            "mcr.microsoft.com/devcontainers\\python:1",
        )
        with mock.patch.object(
            local_cache.subprocess, "run", side_effect=AssertionError("no process")
        ):
            for image, expected in valid.items():
                with tempfile.TemporaryDirectory() as directory:
                    dockerfile = Path(directory, ".devcontainer", "Dockerfile")
                    dockerfile.parent.mkdir(parents=True)
                    dockerfile.write_text(f"FROM {image}\n", encoding="utf-8")
                    self.assertEqual(
                        local_cache.devcontainer_base_image(Path(directory)),
                        expected,
                        image,
                    )
            for image in invalid:
                with tempfile.TemporaryDirectory() as directory:
                    dockerfile = Path(directory, ".devcontainer", "Dockerfile")
                    dockerfile.parent.mkdir(parents=True)
                    dockerfile.write_text(f"FROM {image}\n", encoding="utf-8")
                    with self.assertRaises(RuntimeError, msg=image):
                        local_cache.devcontainer_base_image(Path(directory))


class LocalCacheSettingsTests(unittest.TestCase):
    def test_defaults_scale_with_total_and_split(self):
        settings = local_cache.load_settings({})
        self.assertEqual(settings.root, Path("E:/MJobs/local-cache"))
        self.assertEqual(settings.total_size_gb, 60)
        self.assertEqual(settings.mirror_size_gb, 30)
        self.assertEqual(settings.layers_size_gb, 30)
        self.assertEqual(settings.mirror_address, "http://mjobs-docker-mirror:5000")
        self.assertEqual(settings.layer_cache_read_address, "http://mjobs-layer-cache:5000")
        self.assertEqual(
            settings.layer_cache_write_address,
            "http://mjobs-layer-cache-backend:5000",
        )
        larger = local_cache.load_settings({"MJOBS_CACHE_SIZE_GB": "120"})
        self.assertEqual((larger.mirror_size_gb, larger.layers_size_gb), (60, 60))
        split = local_cache.load_settings({
            "MJOBS_CACHE_SIZE_GB": "100",
            "MJOBS_CACHE_MIRROR_SIZE_GB": "40",
            "MJOBS_CACHE_LAYERS_SIZE_GB": "60",
        })
        self.assertEqual((split.mirror_size_gb, split.layers_size_gb), (40, 60))

    def test_rejects_invalid_settings(self):
        for environment in (
            {"MJOBS_CACHE_SIZE_GB": "0"},
            {"MJOBS_CACHE_SIZE_GB": "ten"},
            {"MJOBS_CACHE_SIZE_GB": "60", "MJOBS_CACHE_MIRROR_SIZE_GB": "40", "MJOBS_CACHE_LAYERS_SIZE_GB": "30"},
            {"MJOBS_CACHE_SUBNET": "not-a-subnet"},
            {"MJOBS_CACHE_ROOT": "   "},
            {"MJOBS_DOCKER_MIRROR_HOST": "bad host"},
            {"MJOBS_CACHE_SIZE_GB": "1"},
        ):
            with self.assertRaises(ValueError, msg=str(environment)):
                local_cache.load_settings(environment)

    def test_unraid_root_is_accepted(self):
        settings = local_cache.load_settings({
            "MJOBS_CACHE_ROOT": "/mnt/user/mjobs-cache",
            "MJOBS_CACHE_SIZE_GB": "180",
        })
        self.assertEqual(settings.root.as_posix(), "/mnt/user/mjobs-cache")
        self.assertEqual(settings.total_size_gb, 180)

    def test_rejects_non_local_hosts_and_url_components(self):
        invalid_hosts = (
            "",
            " ",
            "bad host",
            "bad\\host",
            "-cache",
            "cache.example",
            "http://cache.example",
            "cache.example/path",
            "user@cache.example",
            "cache.example:5000",
            "cache.example?x=1",
            "cache.example#frag",
            "cache.example.",
        )
        with mock.patch.object(
            local_cache.subprocess, "run", side_effect=AssertionError("no process")
        ):
            for name in ("MJOBS_DOCKER_MIRROR_HOST", "MJOBS_LAYER_CACHE_HOST"):
                for value in invalid_hosts:
                    with self.assertRaises(ValueError, msg=f"{name}={value!r}"):
                        local_cache.load_settings({name: value})
            for value in ("", "bad network", "http://network", "net/path", "-network"):
                with self.assertRaises(ValueError, msg=f"MJOBS_RUNNERS_NETWORK={value!r}"):
                    local_cache.load_settings({"MJOBS_RUNNERS_NETWORK": value})
            settings = local_cache.load_settings({
                "MJOBS_DOCKER_MIRROR_HOST": "Local-Mirror",
                "MJOBS_LAYER_CACHE_HOST": "local-layers",
                "MJOBS_RUNNERS_NETWORK": "local_network-1.example",
            })
        self.assertEqual(settings.mirror_host, "local-mirror")
        self.assertEqual(settings.layer_host, "local-layers")
        self.assertEqual(settings.runners_network, "local_network-1.example")
        self.assertEqual(settings.mirror_address, "http://local-mirror:5000")
        self.assertEqual(settings.layer_cache_read_address, "http://local-layers:5000")


class LocalCacheGuardAndStatusTests(unittest.TestCase):
    def test_runner_environment_detection(self):
        self.assertIsNone(local_cache.runner_environment({}))
        self.assertEqual(local_cache.runner_environment({"GITHUB_ACTIONS": "true"}), "GITHUB_ACTIONS")
        self.assertEqual(local_cache.runner_environment({"RUNNER_NAME": "zoomies"}), "RUNNER_NAME")
        self.assertEqual(
            local_cache.runner_environment({"MJOBS_LOCAL_RUNNER": "1"}),
            "MJOBS_LOCAL_RUNNER",
        )

    def test_publish_preconditions_require_clean_main_outside_runner(self):
        clean = {
            "branch": "main",
            "dirty": False,
            "head": "a" * 40,
            "origin_main": "a" * 40,
        }
        self.assertIsNone(local_cache.publish_preconditions({}, **clean))
        self.assertIn("runner", local_cache.publish_preconditions({"GITHUB_ACTIONS": "true"}, **clean))
        self.assertIn("branch", local_cache.publish_preconditions({}, **{**clean, "branch": "feature"}))
        self.assertIn("clean", local_cache.publish_preconditions({}, **{**clean, "dirty": True}))
        self.assertIn(
            "origin/main",
            local_cache.publish_preconditions({}, **{**clean, "head": "b" * 40}),
        )

    def test_status_reports_measured_disk_use(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mirror" / "blobs").mkdir(parents=True)
            (root / "layers" / "blobs").mkdir(parents=True)
            (root / "mirror" / "blobs" / "one").write_bytes(b"x" * 1000)
            (root / "layers" / "blobs" / "two").write_bytes(b"y" * 2000)
            settings = local_cache.load_settings({
                "MJOBS_CACHE_ROOT": str(root),
                "MJOBS_CACHE_SIZE_GB": "4",
            })
            report = local_cache.status_report(settings)
            self.assertEqual(report["mirror"]["used_bytes"], 1000)
            self.assertEqual(report["layers"]["used_bytes"], 2000)
            self.assertEqual(report["used_bytes"], 3000)
            self.assertEqual(report["budget_gib"], 4)
            self.assertIsNotNone(report["free_bytes"])
            self.assertEqual(report["cache_network"], "mjobs-local-cache-internal")
            formatted = local_cache.format_status(report)
            self.assertIn("http://mjobs-docker-mirror:5000", formatted)
            self.assertIn("http://mjobs-layer-cache:5000", formatted)
            self.assertIn("http://mjobs-layer-cache-backend:5000", formatted)
            self.assertIn("mjobs-local-cache-internal", formatted)
            json.dumps(report)

    def test_preload_and_deploy_dry_run(self):
        settings = local_cache.load_settings({})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = local_cache.preload(settings, repo=ROOT, dry_run=True, env={})
        self.assertEqual(result["image"], "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm")
        self.assertIn("docker pull mcr.microsoft.com/devcontainers/python:1-3.12-bookworm", output.getvalue())
        self.assertIn(
            "docker push mjobs-layer-cache-backend:5000/mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
            output.getvalue(),
        )
        self.assertIn("mjobs-local-cache-internal", output.getvalue())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory, "cache")
            deploy_settings = local_cache.load_settings({
                "MJOBS_CACHE_ROOT": str(root),
                "MJOBS_CACHE_SIZE_GB": "2",
            })
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                local_cache.deploy(deploy_settings, dry_run=True, env={})
            self.assertFalse(root.exists())
            self.assertIn("docker compose", output.getvalue())

    def test_supported_default_config_reaches_validated_base_image(self):
        settings = local_cache.load_settings(_env_example())
        self.assertEqual(settings.mirror_address, "http://mjobs-docker-mirror:5000")
        self.assertEqual(settings.layer_cache_read_address, "http://mjobs-layer-cache:5000")
        output = io.StringIO()
        with mock.patch.object(
            local_cache.subprocess, "run", side_effect=AssertionError("no process")
        ):
            with contextlib.redirect_stdout(output):
                result = local_cache.preload(settings, repo=ROOT, dry_run=True, env={})
        self.assertEqual(
            result["image"],
            "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
        )
        self.assertIn(
            "mjobs-layer-cache:5000/mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
            output.getvalue(),
        )

    def test_publish_main_dry_run_builds_clean_main_only(self):
        settings = local_cache.load_settings({})
        output = io.StringIO()
        with mock.patch.object(local_cache, "_git", side_effect=["main", "", "a" * 40, "a" * 40]):
            with contextlib.redirect_stdout(output):
                result = local_cache.publish_main(settings, repo=ROOT, dry_run=True, env={})
        text = output.getvalue()
        self.assertIn("buildctl build --frontend dockerfile.v0", text)
        self.assertIn(
            "--export-cache type=registry,ref=mjobs-layer-cache-backend:5000/mjobs/app-buildcache:main,mode=max",
            text,
        )
        self.assertEqual(result["commit"], "a" * 40)
        self.assertEqual(
            result["cache_read_ref"],
            "mjobs-layer-cache:5000/mjobs/app-buildcache:main",
        )
        with mock.patch.object(local_cache, "_git", side_effect=["feature", " M x", "a" * 40, "a" * 40]):
            with self.assertRaises(RuntimeError):
                local_cache.publish_main(settings, repo=ROOT, dry_run=True, env={})


if __name__ == "__main__":
    unittest.main()
