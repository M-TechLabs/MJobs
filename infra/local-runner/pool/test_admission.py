"""Synthetic admission and measurement tests; no Docker/GitHub mutations."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("pool_admission", Path(__file__).with_name("admission.py"))
admission = importlib.util.module_from_spec(spec)
spec.loader.exec_module(admission)


class AdmissionTests(unittest.TestCase):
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
