"""Synthetic admission and measurement tests; no Docker/GitHub mutations."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("pool_admission", Path(__file__).with_name("admission.py"))
admission = importlib.util.module_from_spec(spec)
spec.loader.exec_module(admission)


class AdmissionTests(unittest.TestCase):
    def proxy(self):
        return {"Id": "a" * 64, "Image": admission.IMAGE,
                "State": {"Running": True},
                "Config": {"Labels": admission.reference()["owner_labels"]},
                "HostConfig": {"NanoCpus": 500_000_000, "Memory": 268435456,
                               "MemorySwap": 268435456}}

    def test_exact_proxy_accounted_once_without_removing_incumbent(self):
        incumbent = {"State": {"Running": True}, "HostConfig": {
            "NanoCpus": 8_000_000_000, "Memory": admission.GIB}}
        containers = [incumbent, self.proxy()]
        self.assertEqual(admission.capacity(self.info(12), containers)["status"], "BLOCKED_ENVIRONMENT")
        report = admission.capacity(self.info(12), containers, shared_proxy_id="a" * 64)
        self.assertEqual(report["status"], "CAPACITY_ONLY_PASS")
        self.assertEqual(report["reserved_cpus"], 10)
        self.assertEqual(report["requested_cpus"], 2)
        self.assertEqual(report["requested_memory_bytes"], 4 * admission.GIB)
        self.assertEqual(report["existing_running_containers"], 2)
        self.assertEqual(report["ownership_qualification"], "NOT_VERIFIED")

    def test_proxy_accounting_rejects_missing_duplicate_stopped_or_changed_identity(self):
        cases = [[], [self.proxy(), self.proxy()]]
        for key, value in (("Id", "b" * 64), ("Image", "sha256:" + "b" * 64),
                           ("State", {"Running": False}), ("Config", {"Labels": {}}),
                           ("HostConfig", {"NanoCpus": 0, "Memory": 268435456})):
            cases.append([dict(self.proxy(), **{key: value})])
        for containers in cases:
            with self.subTest(containers=containers):
                report = admission.capacity(self.info(), containers, shared_proxy_id="a" * 64)
                self.assertEqual(report["status"], "BLOCKED_ENVIRONMENT")
                self.assertEqual(report["requested_cpus"], 2.5)
        for value in ("a" * 12, "proxy-name", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                admission.capacity(self.info(), [self.proxy()], shared_proxy_id=value)

    def test_proxy_discount_never_waives_unbounded_incumbent_or_four_slot_decision(self):
        containers = [self.proxy(), {"State": {"Running": True}, "HostConfig": {}}]
        report = admission.capacity(self.info(), containers, shared_proxy_id="a" * 64, slots=4)
        self.assertEqual(report["status"], "BLOCKED_ENVIRONMENT")
        self.assertEqual(report["slot_decision"], "NEW_DECISION_REQUIRED")

    def test_resume_budget_is_not_pass_with_unbounded_gateway(self):
        containers = [{"State": {"Running": True}, "HostConfig": {
            "NanoCpus": 6_000_000_000, "Memory": 32715571200}}]
        report = admission.capacity(self.info(12), containers)
        self.assertEqual(report["requested_cpus"] + report["reserved_cpus"], 10)
        containers.append({"State": {"Running": True}, "HostConfig": {"Memory": 67108864}})
        self.assertEqual(admission.capacity(self.info(12), containers)["status"], "BLOCKED_ENVIRONMENT")

    def test_approved_reserve_and_proxy_fit_incumbent_envelope(self):
        info = self.info(12)
        info["MemTotal"] = 42061246464
        containers = [{"State": {"Running": True}, "HostConfig": {
            "NanoCpus": 8_000_000_000, "Memory": 32715571200}}]
        result = admission.capacity(info, containers)
        self.assertEqual(result["status"], "CAPACITY_ONLY_PASS")
        self.assertEqual(result["reserved_cpus"], 9.5)
        self.assertEqual(result["requested_cpus"], 2.5)
        self.assertEqual(result["shared_proxy_memory_bytes"], 268435456)
        self.assertEqual(result["reserved_memory_bytes"] + result["requested_memory_bytes"], 41573941248)
        containers[0]["HostConfig"]["NanoCpus"] += 1
        self.assertEqual(admission.capacity(info, containers)["status"], "BLOCKED_ENVIRONMENT")

    def test_four_slots_and_existing_proxy_are_not_silently_discounted(self):
        containers = [{"State": {"Running": True}, "HostConfig": {
            "NanoCpus": 8_000_000_000, "Memory": admission.GIB}}]
        report = admission.capacity(self.info(12), containers, slots=4)
        self.assertEqual(report["status"], "BLOCKED_ENVIRONMENT")
        self.assertEqual(report["slot_decision"], "NEW_DECISION_REQUIRED")
        containers.append({"Name": "mjobs-main-integration-proxy", "State": {"Running": True},
                           "HostConfig": {"NanoCpus": 500_000_000, "Memory": 268435456}})
        self.assertEqual(admission.capacity(self.info(12), containers)["status"], "BLOCKED_ENVIRONMENT")

    def test_candidate_cannot_waive_peer_boundary_proxy_budget_or_slot_decision(self):
        baseline = admission.configuration(Path(__file__).with_name("candidate.json"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candidate.json"
            for key, value in (("peer_access_accepted", False), ("forks_hosted", False),
                               ("daemon_reserve_cpus", 1), ("shared_proxy_cpus", 0),
                               ("shared_proxy_memory_bytes", 0), ("activation_authorized", True)):
                changed = json.loads(json.dumps(baseline))
                changed["shared_pair_decision"][key] = value
                path.write_text(json.dumps(changed), encoding="utf-8")
                with self.subTest(key=key), self.assertRaises(ValueError):
                    admission.configuration(path)
            baseline["slots"] = 4
            path.write_text(json.dumps(baseline), encoding="utf-8")
            with self.assertRaises(ValueError):
                admission.configuration(path)

    def info(self, cpus=16, gib=63):
        return {"OSType": "linux", "Architecture": "x86_64", "NCPU": cpus,
                "MemTotal": gib * admission.GIB}

    def test_actual_vm_cannot_admit_maximum_candidate_without_cpu_headroom(self):
        result = admission.capacity(self.info(8, 15), [], slots=4, cpus=2, memory_gib=3)
        self.assertEqual(result["status"], "BLOCKED_ENVIRONMENT")
        self.assertEqual(len(result["errors"]), 2)

    def test_capacity_is_not_activation(self):
        self.assertEqual(admission.capacity(self.info(), [])["status"], "CAPACITY_ONLY_PASS")

    def test_maximum_and_invalid_limits(self):
        for slots in (0, 1, 5, True):
            with self.subTest(slots=slots), self.assertRaises(ValueError):
                admission.capacity(self.info(), [], slots=slots)
        for cpus in (0, -1, float("nan"), float("inf")):
            with self.subTest(cpus=cpus), self.assertRaises(ValueError):
                admission.capacity(self.info(), [], cpus=cpus)
        self.assertEqual(admission.capacity(self.info(), [], slots=4)["status"], "CAPACITY_ONLY_PASS")

    def test_unbounded_incumbents_fail_closed(self):
        container = {"State": {"Running": True}, "HostConfig": {}}
        self.assertIn("unbounded", admission.capacity(self.info(), [container])["errors"][0])
        container["State"]["Running"] = False
        self.assertEqual(admission.capacity(self.info(), [container])["status"], "CAPACITY_ONLY_PASS")

    def test_existing_cpu_and_memory_reservations_count(self):
        container = {"State": {"Running": True}, "HostConfig": {
            "CpuQuota": 1400000, "CpuPeriod": 100000, "Memory": 60 * admission.GIB}}
        self.assertEqual(len(admission.capacity(self.info(), [container])["errors"]), 2)

    def job(self):
        return {"id": 7, "name": "shard", "status": "completed", "conclusion": "success",
                "runner_id": 5, "steps": [{"name": "test"}], "labels": ["self-hosted"],
                "created_at": "2026-12-21T18:00:00Z", "started_at": "2026-12-21T18:00:05Z",
                "completed_at": "2026-12-21T18:00:35Z"}

    def sample(self, job):
        return admission.timing({"id": 2, "head_sha": "a" * 40}, [job])["samples"][0]

    def test_measured_queue_and_wall_time(self):
        sample = self.sample(self.job())
        self.assertEqual(sample["job_queue_seconds"], 5)
        self.assertEqual(sample["job_wall_seconds"], 30)

    def test_unassigned_failed_run_is_not_local_execution(self):
        job = self.job()
        job.update(runner_id=0, steps=[], conclusion="failure")
        sample = self.sample(job)
        self.assertIsNone(sample["job_wall_seconds"])
        self.assertIsNone(sample["job_queue_seconds"])

    def test_missing_job_creation_does_not_use_run_creation(self):
        job = self.job()
        del job["created_at"]
        self.assertEqual(self.sample(job)["queue_status"], "NOT_MEASURED")

    def test_inverted_or_naive_timestamps_fail(self):
        job = self.job()
        job["completed_at"] = "2026-12-21T17:00:00Z"
        with self.assertRaises(ValueError):
            self.sample(job)
        with self.assertRaises(ValueError):
            admission.stamp("2026-12-21T18:00:00")

    def test_unknown_executor_is_not_counted_as_hosted(self):
        job = self.job()
        job["labels"] = ["custom-runner"]
        self.assertEqual(self.sample(job)["executor"], "unknown")

    def test_configuration_rejects_mutable_images_and_unsafe_bounds(self):
        candidate = Path(__file__).with_name("candidate.json")
        baseline = admission.configuration(candidate)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candidate.json"
            for key, value in (("runner_image_id", "runner:latest"), ("slots", 5),
                               ("max_slots", 6), ("pids_limit", -1),
                               ("job_ttl_seconds", 7200), ("contract_sha256", "unreviewed")):
                with self.subTest(key=key):
                    path.write_text(json.dumps(dict(baseline, **{key: value})), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        admission.configuration(path)

    def test_incompatible_workload_image_cannot_be_repinned(self):
        baseline = admission.configuration(Path(__file__).with_name("candidate.json"))
        baseline.update(runner_image_id=admission.INCOMPATIBLE_RUNNER_IMAGE,
                        source_sha="e39331a111b43dd5dcf5d53ba44c9c5d1a62364e")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candidate.json"
            path.write_text(json.dumps(baseline), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "integration workload"):
                admission.configuration(path)


if __name__ == "__main__":
    unittest.main()
