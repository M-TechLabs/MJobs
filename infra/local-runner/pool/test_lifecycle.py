"""Lifecycle fault injection; all adapters are in-memory, no external actions."""
from dataclasses import asdict, replace
import importlib.util
from pathlib import Path
import sys
import unittest

spec = importlib.util.spec_from_file_location("pool_lifecycle", Path(__file__).with_name("lifecycle.py"))
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)


class FixtureAdapter:
    def __init__(self):
        self.calls = []
        self.journal = []
        self.recovered = []
        self.failure = None
        self.exit = None
        self.allowed = True
        self.envelope = None

    def recover(self):
        return self.recovered

    def save(self, lease):
        self.journal.append(asdict(lease))

    def event(self, name):
        self.calls.append(name)
        if self.failure == name:
            raise RuntimeError("sensitive diagnostic must not escape")

    def admit(self, contract, active):
        self.event("admit")
        return self.allowed

    def network(self, lease, contract):
        self.event("network")
        return "network_" + lease.key

    def container(self, lease, contract):
        self.event("container")
        return "container_" + lease.key

    def jit(self, lease, contract):
        self.event("jit")
        self.envelope = core.Jit("runner_" + lease.key, "synthetic-single-use-envelope")
        return self.envelope

    def start_stdin(self, lease, jit):
        assert jit == "synthetic-single-use-envelope"
        self.event("stdin")

    def poll(self, lease):
        self.event("poll")
        return self.exit

    def remove(self, kind, resource_id, lease):
        assert resource_id == kind + "_" + lease.key
        self.event("remove-" + kind)
        return True


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.backend = FixtureAdapter()
        self.contract = core.Contract("sha256:" + "1" * 64, "2" * 40,
                                      "sha256:" + "3" * 64, "4" * 64, 500,
                                      writable_qualified=True, network_qualified=True,
                                      network_scope="per-job", runtime_kind="ephemeral-jit-readonly")
        self.pool = core.Pool(self.backend, self.contract, stop_at=1000)

    def launch(self, key="5" * 32, now=100):
        return self.pool.launch(key, now=now, main_sha="2" * 40)

    def test_successful_single_job_cleanup_and_no_secret_journal(self):
        lease = self.launch()
        self.assertEqual(lease.phase, "running")
        self.assertEqual(self.backend.envelope.config, "")
        self.assertNotIn("synthetic-single-use-envelope", repr(self.backend.journal))
        self.backend.exit = 0
        self.pool.tick(now=101)
        self.assertEqual((lease.phase, lease.result), ("removed", 0))
        self.assertEqual(self.backend.calls[-3:], ["remove-container", "remove-runner", "remove-network"])

    def test_fresh_container_per_job_and_never_reuse_lease(self):
        first = self.launch()
        self.backend.exit = 0
        self.pool.tick(now=101)
        second = self.launch("6" * 32, now=102)
        self.assertNotEqual(first.container_id, second.container_id)
        with self.assertRaises(core.Held):
            self.launch()

    def test_limits_and_explicit_refill(self):
        self.launch()
        self.launch("6" * 32)
        with self.assertRaises(core.Held):
            self.launch("7" * 32)
        self.backend.exit = 1
        self.pool.tick(now=101)
        self.assertEqual(self.backend.calls.count("jit"), 2)
        self.assertTrue(all(lease.result == 1 for lease in self.pool.leases.values()))

    def test_timeout_cleans_container_before_runner_and_network(self):
        lease = self.launch()
        self.pool.tick(now=1000)
        self.assertEqual(lease.result, 124)
        self.assertEqual(lease.phase, "removed")
        with self.assertRaises(core.Held):
            self.launch("6" * 32, now=1000)

    def test_mutation_failures_quarantine_without_guessing_cleanup(self):
        for phase in ("network", "container", "jit", "stdin"):
            with self.subTest(phase=phase):
                self.setUp()
                self.backend.failure = phase
                with self.assertRaises(core.Held) as result:
                    self.launch()
                self.assertNotIn("sensitive", str(result.exception))
                self.assertEqual(self.backend.journal[-1]["phase"], "quarantined")
                self.assertTrue(self.pool.blocked)
                self.assertFalse(any(call.startswith("remove") for call in self.backend.calls))
                with self.assertRaises(core.Held):
                    self.launch("6" * 32)

    def test_cleanup_failure_stops_remaining_removals(self):
        self.launch()
        self.backend.exit = 0
        self.backend.failure = "remove-container"
        with self.assertRaises(core.Held):
            self.pool.tick(now=101)
        self.assertNotIn("remove-runner", self.backend.calls)
        self.assertNotIn("remove-network", self.backend.calls)

    def test_contract_admission_denials_do_not_create_resources(self):
        for changes in ({"writable_qualified": False}, {"network_qualified": False},
                        {"network_scope": "shared-workload-pair"},
                        {"runtime_kind": "integration-workload"},
                        {"expires_at": 99}, {"main_sha": "9" * 40},
                        {"image_id": "runner:latest"}):
            with self.subTest(changes=changes):
                pool = core.Pool(self.backend, replace(self.contract, **changes), stop_at=1000)
                with self.assertRaises(core.Held):
                    pool.launch("5" * 32, now=100, main_sha="2" * 40)
                self.assertEqual(self.backend.calls, [])

    def test_incompatible_image_rejected_despite_positive_qualification_flags(self):
        contract = replace(self.contract, image_id=
                           "sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2")
        pool = core.Pool(self.backend, contract, stop_at=1000)
        with self.assertRaises(core.Held):
            pool.launch("5" * 32, now=100, main_sha="2" * 40)
        self.assertEqual(self.backend.calls, [])

    def test_resource_admission_denial_does_not_create_resources(self):
        self.backend.allowed = False
        with self.assertRaises(core.Held):
            self.launch()
        self.assertEqual(self.backend.calls, ["admit"])

    def test_admission_error_does_not_disclose_adapter_diagnostics(self):
        self.backend.failure = "admit"
        with self.assertRaises(core.Held) as result:
            self.launch()
        self.assertNotIn("sensitive", str(result.exception))

    def test_invalid_time_never_launches(self):
        for value in (float("nan"), float("inf"), True):
            with self.subTest(value=value), self.assertRaises(core.Held):
                self.launch(now=value)
        self.assertEqual(self.backend.calls, [])

    def test_record_ids_before_next_mutation(self):
        self.launch()
        journal = {item["phase"]: item for item in self.backend.journal}
        self.assertIsNone(journal["creating-network"]["network_id"])
        self.assertIsNotNone(journal["creating-container"]["network_id"])
        self.assertIsNotNone(journal["registering"]["container_id"])
        self.assertIsNotNone(journal["starting"]["runner_id"])

    def test_restart_with_unfinished_journal_blocks_replay(self):
        self.backend.recovered = [core.Lease("5" * 32, 900, phase="creating-container")]
        pool = core.Pool(self.backend, self.contract, stop_at=1000)
        with self.assertRaises(core.Held):
            pool.launch("6" * 32, now=100, main_sha="2" * 40)
        self.assertEqual(self.backend.calls, [])

    def test_jit_repr_omits_sensitive_value(self):
        self.assertNotIn("private", repr(core.Jit("runner_1", "private")))


if __name__ == "__main__":
    unittest.main()
