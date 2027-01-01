"""Compose recovery always targets an explicitly isolated fixture project."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


PROJECT = "mjobs-fixture-a1b2c3d4e5f6"
PORT = 23456
BASELINE = {
    "application_id": "application-fixture-1",
    "operation_id": "operation-baseline-1",
    "profile_id": "profile-fixture-1",
    "request_id": "ui-recovery-request-1",
    "confirmation": {"application_id": "application-fixture-1", "receipt": "MOCK-application-fixture-1",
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


class ComposeRecoveryTargetTests(unittest.TestCase):
    def test_public_inventory_digest_survives_two_real_fixture_lifecycle_observations(self):
        from fastapi.testclient import TestClient

        from apps.api.main import create_app
        from cli.compose_recovery import collect_public_job_inventory
        from fixtures.mock_server import fixture_server
        from packages.persistence.store import Store
        from services.discovery.search_profiles import save_search_profile
        from tests.integration.test_spine import PROFILE
        from workers.tasks import execute_operation

        with tempfile.TemporaryDirectory(prefix="mjobs-public-job-lifecycle-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(dict(PROFILE))
                save_search_profile(store, {
                    "id": "lifecycle-search", "profile_id": PROFILE["id"],
                    "name": "Synthetic Data Engineer search", "include_titles": ["Data Engineer"],
                    "enabled": True,
                })
                with fixture_server() as origin:
                    app = create_app(store, origin, root,
                                     "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                    inventories = []
                    lifecycle_observations = []
                    for index in range(2):
                        request_id = f"lifecycle-collection-{index}"
                        with TestClient(app) as client:
                            queued = client.post("/discovery", json={
                                "profile_id": PROFILE["id"],
                                "search_profile_id": "lifecycle-search",
                                "request_id": request_id,
                            })
                        self.assertEqual(queued.status_code, 202, queued.text)
                        with patch.dict(os.environ, {
                            "MJOBS_DATABASE_URL": store.url,
                            "MJOBS_MOCK_ORIGIN": origin,
                            "MJOBS_OUTPUT_DIR": str(root),
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                        }):
                            result = execute_operation(queued.json()["operation_id"])
                        self.assertEqual(result["status"], "COMPLETED", result)

                        with TestClient(app) as client:
                            def get_json(path):
                                response = client.get(path)
                                self.assertEqual(response.status_code, 200, response.text)
                                return response.json()

                            inventories.append(collect_public_job_inventory(get_json, PROFILE["id"]))
                            detail = get_json(
                                "/jobs/" + inventories[-1]["jobs"][0]["job_id"]
                                + "?profile_id=" + PROFILE["id"])
                        self.assertIn("lifecycle", detail["attributes"])
                        self.assertIn("observation_id", detail["attributes"]["lifecycle"])
                        self.assertIn("observed_at", detail["attributes"]["lifecycle"])
                        lifecycle_observations.append(detail["attributes"]["lifecycle"])

                self.assertGreaterEqual(len(inventories[0]["jobs"]), 1)
                self.assertEqual(inventories[1]["sha256"], inventories[0]["sha256"])
                self.assertNotEqual(lifecycle_observations[0]["observation_id"],
                                    lifecycle_observations[1]["observation_id"])
                self.assertNotEqual(lifecycle_observations[0]["observed_at"],
                                    lifecycle_observations[1]["observed_at"])
                self.assertEqual(lifecycle_observations[0]["authority"],
                                 lifecycle_observations[1]["authority"])
                self.assertEqual(lifecycle_observations[0]["evidence"],
                                 lifecycle_observations[1]["evidence"])
            finally:
                store.engine.dispose()

    def test_public_discovery_operation_binds_request_and_search_without_duplicate_profile_param(self):
        from fastapi.testclient import TestClient

        from apps.api.main import create_app
        from packages.persistence.store import Store
        from services.discovery.search_profiles import save_search_profile
        from tests.integration.test_spine import PROFILE

        with tempfile.TemporaryDirectory(prefix="mjobs-public-discovery-operation-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(dict(PROFILE))
                save_search_profile(store, {
                    "id": "selected-search", "profile_id": PROFILE["id"],
                    "name": "Synthetic selected search", "include_titles": ["Data Engineer"],
                    "enabled": True,
                })
                app = create_app(store, "http://127.0.0.1:1", root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                request_id = "public-discovery-pair-request"
                with TestClient(app) as client:
                    queued = client.post("/discovery", json={
                        "profile_id": PROFILE["id"], "search_profile_id": "selected-search",
                        "request_id": request_id,
                    })
                    self.assertEqual(queued.status_code, 202, queued.text)
                    operation_id = queued.json()["operation_id"]
                    persisted = client.get("/operations/" + operation_id)
                    self.assertEqual(persisted.status_code, 200, persisted.text)
                    public_operation = persisted.json()
                self.assertEqual(public_operation["id"], operation_id)
                self.assertEqual(public_operation["entity_id"], PROFILE["id"])
                self.assertEqual(public_operation["params"]["request_id"], request_id)
                self.assertEqual(public_operation["params"]["search_profile_id"], "selected-search")
                self.assertNotIn("profile_id", public_operation["params"])
            finally:
                store.engine.dispose()

    def test_public_job_inventory_ignores_only_volatile_last_seen_timestamps(self):
        from cli import compose_recovery

        detail = {"id": "job-a", "company_id": "company-a", "company": "Example",
                  "requisition": "A", "title": "Python Developer", "description": "Synthetic A",
                  "skills": ["Python"], "location": "US", "remote_type": "REMOTE",
                  "attributes": {"last_seen_at": "2026-10-18T20:00:00Z", "level": "senior",
                                  "status": "ACTIVE", "lifecycle": {
                                      "observation_id": "fixture-observation-old",
                                      "authority": "DIRECT_EMPLOYER",
                                      "observed_at": "2026-10-18T20:00:00Z",
                                      "evidence": {"kind": "FICTIONAL_LOCAL_SOURCE",
                                                   "snapshot_id": "stable-source-snapshot"}}},
                  "routes": [{"id": "route-a", "company_id": "company-a", "provider": "mock-ats",
                              "tenant": "example", "requisition": "A", "url": "http://mock/apply/A"}],
                  "postings": [{"source": "mock-fixture", "source_job_id": "employer-A",
                                "source_url": "http://mock/jobs/A", "application_url": "http://mock/apply/A",
                                "raw": {"title": "Python Developer", "last_seen_at": "2026-10-18T20:00:00Z",
                                        "description": "Synthetic A"}}]}
        state = {"rows": [{"id": "job-a", "title": "Python Developer"}], "detail": detail}

        def collect():
            return compose_recovery.collect_public_job_inventory(
                lambda path: {"jobs": state["rows"]} if path == "/jobs?profile_id=profile-fixture-1&limit=201"
                else state["detail"], "profile-fixture-1")

        baseline = collect()
        state["detail"]["attributes"]["last_seen_at"] = "2026-10-18T20:05:00Z"
        state["detail"]["attributes"]["lifecycle"]["observed_at"] = "2026-10-18T20:05:00Z"
        state["detail"]["attributes"]["lifecycle"]["observation_id"] = "fixture-observation-new"
        state["detail"]["postings"][0]["raw"]["last_seen_at"] = "2026-10-18T20:05:00Z"
        self.assertEqual(collect()["sha256"], baseline["sha256"])

        changed_attributes = json.loads(json.dumps(state["detail"]))
        changed_attributes["attributes"]["level"] = "junior"
        original_detail = state["detail"]
        state["detail"] = changed_attributes
        with self.assertRaisesRegex(ValueError, "job/source inventory changed"):
            compose_recovery.compare_public_job_inventory(
                {"job_inventory": baseline}, baseline, collect())
        state["detail"] = original_detail

        changed_lifecycle_authority = json.loads(json.dumps(state["detail"]))
        changed_lifecycle_authority["attributes"]["lifecycle"]["authority"] = "AGGREGATOR"
        state["detail"] = changed_lifecycle_authority
        with self.assertRaisesRegex(ValueError, "job/source inventory changed"):
            compose_recovery.compare_public_job_inventory(
                {"job_inventory": baseline}, baseline, collect())
        state["detail"] = original_detail

        changed_copy = json.loads(json.dumps(state["detail"]))
        changed_copy["postings"][0]["raw"]["description"] = "Changed substantive source copy"
        state["detail"] = changed_copy
        with self.assertRaisesRegex(ValueError, "job/source inventory changed"):
            compose_recovery.compare_public_job_inventory(
                {"job_inventory": baseline}, baseline, collect())
        state["detail"] = original_detail

        changed_route = json.loads(json.dumps(state["detail"]))
        changed_route["routes"][0]["url"] = "http://mock/apply/changed"
        state["detail"] = changed_route
        with self.assertRaisesRegex(ValueError, "job/source inventory changed"):
            compose_recovery.compare_public_job_inventory(
                {"job_inventory": baseline}, baseline, collect())
        state["detail"] = original_detail

        state["detail"] = json.loads(json.dumps(original_detail))
        state["detail"]["routes"] = []
        with self.assertRaisesRegex(ValueError, "missing application routes or source copies"):
            collect()
        state["detail"] = json.loads(json.dumps(original_detail))
        state["detail"]["postings"] = []
        with self.assertRaisesRegex(ValueError, "missing application routes or source copies"):
            collect()
        state["detail"] = original_detail
        state["rows"] = []
        with self.assertRaisesRegex(ValueError, "at least one profile-scoped job"):
            collect()

    def test_public_job_inventory_records_canonical_and_source_copy_identity(self):
        from cli import compose_recovery

        calls = []
        rows = [{"id": "job-b", "title": "Data Engineer"},
                {"id": "job-a", "title": "Python Developer"}]
        details = {
            "job-a": {"id": "job-a", "company_id": "company-a", "company": "Example",
                      "requisition": "A", "title": "Python Developer", "description": "Synthetic A",
                      "skills": ["Python"], "location": "US", "remote_type": "REMOTE",
                      "attributes": {}, "routes": [{"id": "route-a", "provider": "mock-ats",
                          "tenant": "example", "requisition": "A", "url": "http://mock/apply/A"}],
                      "postings": [{"source": "mock-fixture", "source_job_id": "employer-A",
                          "source_url": "http://mock/jobs/A", "application_url": "http://mock/apply/A",
                          "raw": {"title": "Python Developer"}}]},
            "job-b": {"id": "job-b", "company_id": "company-a", "company": "Example",
                      "requisition": "B", "title": "Data Engineer", "description": "Synthetic B",
                      "skills": ["Python", "SQL"], "location": "US", "remote_type": "REMOTE",
                      "attributes": {}, "routes": [{"id": "route-b", "provider": "mock-ats",
                          "tenant": "example", "requisition": "B", "url": "http://mock/apply/B"}],
                      "postings": [{"source": "mock-fixture", "source_job_id": "employer-B",
                          "source_url": "http://mock/jobs/B", "application_url": "http://mock/apply/B",
                          "raw": {"title": "Data Engineer"}}]},
        }

        def get_json(path):
            calls.append(path)
            if path == "/jobs?profile_id=profile-fixture-1&limit=201":
                return {"jobs": rows}
            return details[path.split("/jobs/", 1)[1].split("?", 1)[0]]

        inventory = compose_recovery.collect_public_job_inventory(
            get_json, "profile-fixture-1")
        self.assertEqual(inventory["job_count"], 2)
        self.assertEqual(inventory["source_copy_count"], 2)
        self.assertEqual({row["job_id"] for row in inventory["jobs"]}, {"job-a", "job-b"})
        self.assertEqual(len(calls), 3)
        baseline = {"job_inventory": inventory}
        self.assertEqual(compose_recovery.compare_public_job_inventory(
            baseline, inventory, inventory)["result"], "PASS")

        changed = json.loads(json.dumps(inventory))
        changed["jobs"][0]["source_copies_sha256"] = "0" * 64
        changed["sha256"] = compose_recovery._inventory_digest(changed["jobs"])
        with self.assertRaisesRegex(ValueError, "job/source inventory changed"):
            compose_recovery.compare_public_job_inventory(baseline, inventory, changed)

    def test_legacy_baseline_does_not_infer_job_inventory_from_other_domains(self):
        from cli import compose_recovery

        self.assertEqual(compose_recovery.compare_public_job_inventory(
            {}, {"profile_id": BASELINE["profile_id"]},
            {"profile_id": BASELINE["profile_id"]}), {
                "result": "NOT_RUN",
                "reason": "Baseline has no canonical public job/source-copy inventory",
            })

    def test_recovery_uses_one_explicit_fixture_project_and_loopback_port(self):
        from cli import compose_recovery

        job_details = {"id": "profile-job-1", "company_id": "company-fixture-1",
                       "company": "Example Fixture", "requisition": "B",
                       "title": "Data Engineer", "description": "Synthetic fixture job",
                       "skills": ["Python", "SQL"], "location": "US", "remote_type": "REMOTE",
                       "attributes": {}, "routes": [{"id": "route-fixture-1",
                           "company_id": "company-fixture-1", "provider": "mock-ats",
                           "tenant": "example", "requisition": "B",
                           "url": "http://mock/ats/apply/B"}],
                       "postings": [{"source": "mock-fixture", "source_job_id": "employer-B",
                           "source_url": "http://mock/jobs/B", "application_url": "http://mock/ats/apply/B",
                           "raw": {"title": "Data Engineer", "skills": ["Python", "SQL"]}}]}
        job_list = {"jobs": [{"id": "profile-job-1", "title": "Data Engineer"}]}
        def public_jobs(path):
            if path == "/jobs?profile_id=profile-fixture-1&limit=201":
                return job_list
            if path == "/jobs/profile-job-1?profile_id=profile-fixture-1":
                return job_details
            raise AssertionError("unexpected public inventory route: " + path)
        inventory = compose_recovery.collect_public_job_inventory(public_jobs, "profile-fixture-1")
        baseline = {**BASELINE, "job_inventory": inventory}

        compose_calls = []
        http_calls = []
        events = []
        ready_responses = iter((
            _Response({"checks": {"queue": False}}, status_code=503),
            _Response({"checks": {"queue": True}}),
            _Response({"checks": {"queue": True}}),
        ))

        def request(method, path, **kwargs):
            http_calls.append((method, path, kwargs))
            events.append(("http", method, path))
            if method == "GET" and path == "/jobs?profile_id=profile-fixture-1&limit=201":
                return _Response(job_list)
            if method == "GET" and path == "/jobs/profile-job-1?profile_id=profile-fixture-1":
                return _Response(job_details)
            if method == "POST" and path == "/discovery":
                return _Response({"state": "QUEUED", "operation_id": "operation-recovery-1"})
            if method == "GET" and path == "/operations/operation-recovery-1":
                return _Response({"state": "COMPLETED"})
            if method == "GET" and path == "/profiles/profile-fixture-1/applications/application-fixture-1":
                return _Response({"state": "CONFIRMED", "confirmation": BASELINE["confirmation"]})
            if method == "GET" and path == "/operations/operation-baseline-1":
                return _Response({"state": "COMPLETED"})
            if method == "GET" and path.endswith("/mock-runs/" + BASELINE["request_id"]):
                return _Response({"operation_id": BASELINE["operation_id"], "state": "COMPLETED",
                                  "external_submission_enabled": False})
            if method == "POST" and path.endswith("/mock-run"):
                self.assertEqual(kwargs["json"]["request_id"], BASELINE["request_id"])
                return _Response({"operation_id": BASELINE["operation_id"], "state": "COMPLETED",
                                  "replayed": True, "external_submission_enabled": False})
            return _Response({})

        client = unittest.mock.MagicMock()
        client.__enter__.return_value = client
        client.request.side_effect = request

        def get(path, **kwargs):
            http_calls.append(("GET", path, kwargs))
            return next(ready_responses)

        client.get.side_effect = get
        worker_counts = iter((1, 1, 2))
        redis_available = True
        worker_recreated = False

        def run_bounded(command, *, timeout, action, environment=None):
            nonlocal redis_available, worker_recreated
            compose_calls.append((list(command), dict(environment or {})))
            events.append(("docker", tuple(command)))
            if command[:2] == ["docker", "compose"]:
                if "stop" in command and "redis" in command:
                    redis_available = False
                if "start" in command and "redis" in command:
                    redis_available = True
                if "up" in command and command[-1] == "worker":
                    worker_recreated = True
                if "ps" in command:
                    service = command[-1]
                    if service == "worker" and worker_recreated:
                        return "replacement-fixture-worker\n"
                    return "container-fixture-" + service + "\n"
                if "exec" in command:
                    return json.dumps(BASELINE["confirmation"])
                return ""
            if command[:2] == ["docker", "inspect"]:
                if command[-1] == "container-fixture-worker" and worker_recreated:
                    raise RuntimeError("Inspect fixture container health failed with exit code 1")
                service = command[-1].removeprefix("container-fixture-")
                if command[-1] == "replacement-fixture-worker":
                    service = "worker"
                if ".State.Health" in command[3]:
                    health = "unhealthy" if service == "api" and not redis_available else "healthy"
                    return f"running|{health}\n"
                labels = {
                    "com.docker.compose.project": PROJECT,
                    "com.docker.compose.service": service,
                    "com.docker.compose.project.config_files": compose_recovery.expected_config_files_label(
                        compose_recovery.resolve_compose_files()),
                    "com.docker.compose.project.working_dir": str(compose_recovery.REPOSITORY_ROOT),
                }
                return json.dumps(labels) + "|1|running\n"
            self.fail(f"unexpected subprocess target: {command!r}")

        root = Path(compose_recovery.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=root) as temporary:
            override_path = Path(temporary) / "runtime.override.yml"
            override_path.write_text("services: {}\n", encoding="utf-8")
            config_paths = (str((root / "compose.yml").resolve()), str(override_path.resolve()))
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "evidence.json"
            baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

            with patch.dict(os.environ, {"COMPOSE_FILE": os.pathsep.join(config_paths)}), \
                    patch.object(compose_recovery.httpx, "Client", return_value=client) as http_client, \
                    patch.object(compose_recovery, "_run_bounded", side_effect=run_bounded), \
                    patch.object(compose_recovery, "worker_restart_count", side_effect=lambda *args, **kwargs: next(worker_counts)) as restart_count, \
                    patch.object(compose_recovery.subprocess, "Popen", side_effect=AssertionError("subprocess must be stubbed")):
                compose_recovery.run(baseline_path, evidence_path, project_name=PROJECT, port=PORT)
                self.assertEqual(restart_count.call_count, 3)

            http_client.assert_called_once_with(
                base_url=f"http://127.0.0.1:{PORT}", timeout=15, trust_env=False,
            )
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))

        self.assertTrue(compose_calls, "recovery should exercise its mocked Compose sequence")
        compose_file = str(root / "compose.yml")
        for command, environment in compose_calls:
            if command[:2] == ["docker", "compose"]:
                file_flags = [index for index, item in enumerate(command) if item == "--file"]
                self.assertEqual([command[index + 1] for index in file_flags], list(config_paths))
                self.assertEqual(command[command.index("--profile") + 1], "fixture")
                self.assertEqual(command[command.index("--project-name") + 1], PROJECT)
                self.assertEqual(environment.get("MJOBS_PORT"), str(PORT))
                self.assertEqual(environment.get("COMPOSE_PROFILES"), "fixture")
                self.assertEqual(environment.get("COMPOSE_FILE"), os.pathsep.join(config_paths))
            else:
                self.assertEqual(command[:2], ["docker", "inspect"])
        self.assertTrue(any(command[:2] == ["docker", "inspect"]
                            and command[-1] == "container-fixture-worker" for command, _ in compose_calls))

        inspect_calls = [command for command, _ in compose_calls
                         if command[:2] == ["docker", "inspect"] and ".Config.Labels" in command[3]]
        # Initial preflight (10), post-restart identity checks for redis/worker/source-worker
        # before health waits (3), then recovered preflight (10).
        self.assertEqual(len(inspect_calls), 2 * len(compose_recovery.RECOVERY_MUTATION_SERVICES) + 3)
        replacement_inspections = [command for command, _ in compose_calls
                                   if command[:2] == ["docker", "inspect"]
                                   and command[-1] == "replacement-fixture-worker"]
        self.assertEqual(len(replacement_inspections), 4)
        self.assertIn(".Config.Labels", replacement_inspections[0][3])
        self.assertIn(".State.Health", replacement_inspections[1][3])
        self.assertIn(".Config.Labels", replacement_inspections[2][3])
        self.assertIn(".State.Health", replacement_inspections[3][3])
        self.assertTrue(any(command[-4:] == ["ps", "--all", "-q", "worker"] for command, _ in compose_calls
                            if command[:2] == ["docker", "compose"]))
        self.assertTrue(any("stop" in command and "company-discovery-worker" in command
                            for command, _ in compose_calls))
        self.assertTrue(any("start" in command and "company-discovery-worker" in command
                            for command, _ in compose_calls))
        self.assertTrue(any('stop' in command and 'ai-worker' in command for command, _ in compose_calls))
        self.assertTrue(any('start' in command and 'ai-worker' in command for command, _ in compose_calls))
        self.assertEqual(evidence["result"], "PASS")
        self.assertEqual(evidence["public_job_inventory_recovery"]["result"], "PASS")
        self.assertEqual(evidence["public_job_inventory_recovery"]["job_count"], 1)
        self.assertEqual(evidence["public_job_inventory_recovery"]["source_copy_count"], 1)
        self.assertIn("container_health", evidence)
        health = evidence["container_health"]
        self.assertEqual(set(health["before"]), set(compose_recovery.RECOVERY_RESTART_SERVICES))
        self.assertTrue(all(row == {"status": "running", "health": "healthy"}
                            for row in health["before"].values()))
        self.assertEqual(health["redis_outage"]["api"], {"status": "running", "health": "unhealthy"})
        self.assertEqual(health["after"], health["before"])

        urls = [call[1] for call in http_calls]
        self.assertIn("/discovery", urls)
        self.assertIn("/operations/operation-recovery-1", urls)
        recovery_request_path = ("/profiles/profile-fixture-1/applications/application-fixture-1/"
                                 "mock-runs/" + BASELINE["request_id"])
        self.assertIn(recovery_request_path, urls)
        recovery_reads = [index for index, call in enumerate(http_calls)
                          if call[0] == "GET" and call[1] == recovery_request_path]
        self.assertEqual(len(recovery_reads), 2)
        replay_index = next(index for index, call in enumerate(http_calls)
                            if call[0] == "POST" and call[1].endswith("/mock-run"))
        self.assertLess(recovery_reads[0], recovery_reads[1])
        self.assertLess(recovery_reads[1], replay_index)
        restart_event = max(index for index, event in enumerate(events)
                            if event[0] == "docker" and "restart" in event[1])
        replay_event = next(index for index, event in enumerate(events)
                            if event[0] == "http" and event[1] == "POST" and event[2].endswith("/mock-run"))
        post_restart_read_event = max(index for index, event in enumerate(events)
                                      if event[0] == "http" and event[1] == "GET"
                                      and event[2] == recovery_request_path)
        self.assertLess(restart_event, post_restart_read_event)
        self.assertLess(post_restart_read_event, replay_event)
        self.assertEqual(http_calls[replay_index][2]["json"], {
            "submit": True, "request_id": BASELINE["request_id"],
        })
        self.assertTrue(all(call[0] != "POST" or not call[1].endswith("/mock-run")
                            or call[2]["json"].get("request_id") == BASELINE["request_id"]
                            for call in http_calls))
        self.assertTrue(any(command[:2] == ["docker", "compose"]
                            and "ps" in command and "--all" in command for command, _ in compose_calls))
        self.assertEqual(evidence["compose_target"], {
            "project_name": PROJECT,
            "port": PORT,
            "compose_files": list(config_paths),
            "compose_config_files_label": ",".join(config_paths),
            "project_directory": str(Path(compose_recovery.__file__).resolve().parents[1]),
            "profile": "fixture",
            "services": list(compose_recovery.RECOVERY_RESTART_SERVICES),
        })

    def test_unconfirmed_application_never_replays_request(self):
        from cli import compose_recovery

        calls = []
        client = unittest.mock.MagicMock()
        client.__enter__.return_value = client
        client.request.side_effect = lambda method, path, **kwargs: (
            calls.append((method, path, kwargs))
            or _Response({"state": "SUBMISSION_UNCONFIRMED", "confirmation": None})
        )
        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "evidence.json"
            baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
            with patch.object(compose_recovery, "preflight_recovery_targets", return_value={
                    service: {"status": "running"} for service in compose_recovery.RECOVERY_MUTATION_SERVICES
            }) as preflight, \
                    patch.object(compose_recovery.httpx, "Client", return_value=client), \
                    patch.object(compose_recovery, "compose") as compose:
                with self.assertRaisesRegex(RuntimeError, "same confirmed mock receipt"):
                    compose_recovery.run(baseline_path, evidence_path, PROJECT, PORT)
        preflight.assert_called_once_with(
            PROJECT, PORT, config_files=compose_recovery.resolve_compose_files())
        self.assertFalse(any(method == "POST" and path.endswith("/mock-run")
                             for method, path, _ in calls))
        compose.assert_not_called()

    def test_invalid_ui_baseline_fails_before_runtime_access(self):
        from cli import compose_recovery

        for change in (
            {"request_id": None},
            {"external_submission_enabled": True},
            {"confirmation": {"receipt_id": "receipt-fixture-1", "submission_count": 2}},
            {"profile_id": "fixture/profile?admin=true"},
            {"application_id": "../other-application"},
            {"implementation_progress": 1234},
            {"implementation_progress": {"current_phase": "INCOMPLETE"}},
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                baseline = dict(BASELINE)
                baseline.update(change)
                baseline_path = Path(temporary) / "baseline.json"
                evidence_path = Path(temporary) / "evidence.json"
                baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
                with patch.object(compose_recovery, "_run_bounded") as docker, \
                        patch.object(compose_recovery.httpx, "Client") as client:
                    with self.assertRaises(ValueError):
                        compose_recovery.run(baseline_path, evidence_path, PROJECT, PORT)
                docker.assert_not_called()
                client.assert_not_called()

    def test_container_preflight_failure_has_no_mutation_or_finalizer_start(self):
        from cli import compose_recovery

        label_mismatches = (
            ("com.docker.compose.project", "mjobs-fixture-ffffffffffff"),
            ("com.docker.compose.service", "foreign-service"),
            ("com.docker.compose.project.config_files", "C:/different/compose.yml"),
            ("com.docker.compose.project.working_dir", "C:/different/workdir"),
        )
        for label, foreign_value in label_mismatches:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary:
                commands = []
                service_name = [None]

                def run_bounded(command, *, timeout, action, environment=None):
                    commands.append(list(command))
                    if command[:2] == ["docker", "compose"]:
                        service_name[0] = command[-1]
                        return "foreign-container\n"
                    labels = {
                        "com.docker.compose.project": PROJECT,
                        "com.docker.compose.service": service_name[0],
                        "com.docker.compose.project.config_files": str(compose_recovery.COMPOSE_FILE.resolve()),
                        "com.docker.compose.project.working_dir": str(compose_recovery.REPOSITORY_ROOT.resolve()),
                    }
                    labels[label] = foreign_value
                    return json.dumps(labels) + "|0|running\n"

                baseline_path = Path(temporary) / "baseline.json"
                evidence_path = Path(temporary) / "evidence.json"
                baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
                with patch.object(compose_recovery, "_run_bounded", side_effect=run_bounded), \
                        patch.object(compose_recovery.httpx, "Client") as client:
                    with self.assertRaisesRegex(RuntimeError, "unexpected target"):
                        compose_recovery.run(baseline_path, evidence_path, PROJECT, PORT)

                self.assertTrue(commands)
                self.assertTrue(all("stop" not in command and "start" not in command and "restart" not in command
                                    and "up" not in command for command in commands))
                client.assert_not_called()

    def test_preflight_rejects_missing_ambiguous_or_stopped_services(self):
        from cli import compose_recovery

        cases = (("", "missing or ambiguous"), ("container-a\ncontainer-b\n", "missing or ambiguous"),
                 ("container-a\n", "not running"))
        for container_ids, expected_error in cases:
            with self.subTest(container_ids=container_ids, expected_error=expected_error), \
                    tempfile.TemporaryDirectory() as temporary:
                baseline_path = Path(temporary) / "baseline.json"
                evidence_path = Path(temporary) / "evidence.json"
                baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")
                commands = []
                service_name = [None]

                def run_bounded(command, *, timeout, action, environment=None):
                    commands.append(list(command))
                    if command[:2] == ["docker", "compose"]:
                        service_name[0] = command[-1]
                        return container_ids
                    labels = {
                        "com.docker.compose.project": PROJECT,
                        "com.docker.compose.service": service_name[0],
                        "com.docker.compose.project.config_files": str(compose_recovery.COMPOSE_FILE.resolve()),
                        "com.docker.compose.project.working_dir": str(compose_recovery.REPOSITORY_ROOT.resolve()),
                    }
                    status = "exited" if expected_error == "not running" else "running"
                    return json.dumps(labels) + "|0|" + status + "\n"

                with patch.object(compose_recovery, "_run_bounded", side_effect=run_bounded), \
                        patch.object(compose_recovery.httpx, "Client") as client:
                    with self.assertRaisesRegex(RuntimeError, expected_error):
                        compose_recovery.run(baseline_path, evidence_path, PROJECT, PORT)

                self.assertTrue(commands)
                self.assertTrue(all((command[:2] == ["docker", "compose"] and "ps" in command)
                                    or command[:2] == ["docker", "inspect"] for command in commands))
                client.assert_not_called()

    def test_invalid_or_missing_target_is_rejected_before_compose_or_http(self):
        from cli import compose_recovery

        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "evidence.json"
            baseline_path.write_text(json.dumps(BASELINE), encoding="utf-8")

            cases = (
                {"project_name": "mjobs-personal", "port": PORT},
                {"project_name": "mjobs-fixture-not-hex!", "port": PORT},
                {"project_name": PROJECT, "port": 1023},
                {"project_name": PROJECT, "port": 65536},
            )
            for target in cases:
                with self.subTest(target=target):
                    with patch.object(compose_recovery, "_run_bounded") as docker, \
                            patch.object(compose_recovery.httpx, "Client") as http_client:
                        with self.assertRaises(ValueError):
                            compose_recovery.run(baseline_path, evidence_path, **target)
                    docker.assert_not_called()
                    http_client.assert_not_called()

            with patch.object(compose_recovery, "_run_bounded") as docker, \
                    patch.object(compose_recovery.httpx, "Client") as http_client:
                with self.assertRaises(TypeError):
                    compose_recovery.run(baseline_path, evidence_path)
            docker.assert_not_called()
            http_client.assert_not_called()

    def test_cli_requires_and_forwards_explicit_project_and_port(self):
        from cli import compose_recovery

        with patch.object(compose_recovery, "run") as run:
            compose_recovery.main([
                "--baseline", "baseline.json",
                "--evidence", "evidence.json",
                "--project-name", PROJECT,
                "--port", str(PORT),
            ])
        run.assert_called_once_with("baseline.json", "evidence.json", PROJECT, PORT)

        with patch.object(compose_recovery, "run") as run:
            with self.assertRaises(SystemExit):
                compose_recovery.main(["--baseline", "baseline.json", "--evidence", "evidence.json"])
        run.assert_not_called()

    def test_recovery_records_implementation_progress_checkpoint_action(self):
        from cli import compose_recovery

        valid_progress = {
            "current_phase": "M3_VERIFIED",
            "completed_steps": ["Step 1"],
            "files_added": ["file1.txt"],
            "files_modified": ["file2.txt"],
            "tests_completed": ["test 1"],
            "tests_remaining": ["test 2"],
            "migrations_applied": [],
            "live_integrations_tested": [],
            "known_errors": [],
            "known_limitations": [],
            "last_safe_checkpoint": "git:abc1234",
        }
        baseline = dict(BASELINE, implementation_progress=valid_progress)

        ready_responses = iter((
            _Response({"checks": {"queue": False}}, status_code=503),
            _Response({"checks": {"queue": True}}),
            _Response({"checks": {"queue": True}}),
        ))

        def request(method, path, **kwargs):
            if method == "POST" and path == "/discovery":
                return _Response({"state": "QUEUED", "operation_id": "operation-recovery-1"})
            if method == "GET" and path == "/operations/operation-recovery-1":
                return _Response({"state": "COMPLETED"})
            if method == "GET" and path == "/profiles/profile-fixture-1/applications/application-fixture-1":
                return _Response({"state": "CONFIRMED", "confirmation": BASELINE["confirmation"]})
            if method == "GET" and path == "/operations/operation-baseline-1":
                return _Response({"state": "COMPLETED"})
            if method == "GET" and path.endswith("/mock-runs/" + BASELINE["request_id"]):
                return _Response({"operation_id": BASELINE["operation_id"], "state": "COMPLETED",
                                  "external_submission_enabled": False})
            if method == "POST" and path.endswith("/mock-run"):
                return _Response({"operation_id": BASELINE["operation_id"], "state": "COMPLETED",
                                  "replayed": True, "external_submission_enabled": False})
            return _Response({})

        client = unittest.mock.MagicMock()
        client.__enter__.return_value = client
        client.request.side_effect = request
        client.get.side_effect = lambda path, **kwargs: next(ready_responses)
        worker_counts = iter((1, 1, 2))
        redis_available = True
        worker_recreated = False

        def run_bounded(command, *, timeout, action, environment=None):
            nonlocal redis_available, worker_recreated
            if command[:2] == ["docker", "compose"]:
                if "stop" in command and "redis" in command:
                    redis_available = False
                if "start" in command and "redis" in command:
                    redis_available = True
                if "up" in command and command[-1] == "worker":
                    worker_recreated = True
                if "ps" in command:
                    service = command[-1]
                    if service == "worker" and worker_recreated:
                        return "replacement-fixture-worker\n"
                    return "container-fixture-" + service + "\n"
                if "exec" in command:
                    return json.dumps(BASELINE["confirmation"])
                return ""
            if command[:2] == ["docker", "inspect"]:
                service = command[-1].removeprefix("container-fixture-")
                if command[-1] == "replacement-fixture-worker":
                    service = "worker"
                if ".State.Health" in command[3]:
                    health = "unhealthy" if service == "api" and not redis_available else "healthy"
                    return f"running|{health}\n"
                labels = {
                    "com.docker.compose.project": PROJECT,
                    "com.docker.compose.service": service,
                    "com.docker.compose.project.config_files": compose_recovery.expected_config_files_label(
                        compose_recovery.resolve_compose_files()),
                    "com.docker.compose.project.working_dir": str(compose_recovery.REPOSITORY_ROOT),
                }
                return json.dumps(labels) + "|1|running\n"
            self.fail(f"unexpected subprocess target: {command!r}")

        with tempfile.TemporaryDirectory() as temporary:
            baseline_path = Path(temporary) / "baseline.json"
            evidence_path = Path(temporary) / "evidence.json"
            baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

            with patch.object(compose_recovery.httpx, "Client", return_value=client), \
                    patch.object(compose_recovery, "_run_bounded", side_effect=run_bounded), \
                    patch.object(compose_recovery, "worker_restart_count", side_effect=lambda *args, **kwargs: next(worker_counts)):
                compose_recovery.run(baseline_path, evidence_path, project_name=PROJECT, port=PORT)

            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(evidence["result"], "PASS")
            self.assertEqual(evidence["implementation_progress"], valid_progress)
            self.assertTrue(any(
                item["action"] == "Implementation progress journal and authoritative checkpoint survived restart"
                and item["result"] == "PASS"
                and item["checkpoint"] == "git:abc1234"
                for item in evidence["actions"]
            ))


if __name__ == "__main__":
    unittest.main()
