"""Synthetic shared-pair receipt/refcount contracts; no live resource actions."""
import unittest
from dataclasses import asdict, replace

from journal import validate
from proxy_contract import IMAGE, SHARED_DECISION
from test_lifecycle import FixtureAdapter, core


class SharedFixture(FixtureAdapter):
    def __init__(self):
        super().__init__()
        self.references = set()
        self.release_counts = []

    def acquire_shared(self, lease, contract, active):
        self.event("acquire-shared")
        assert active == len(self.references)
        assert lease.shared_pair == asdict(contract.shared_pair)
        assert self.journal[-1]["phase"] == "acquiring-shared"
        self.references.add(lease.key)
        return contract.shared_pair

    def check_shared(self, lease, pair, active):
        self.event("check-shared")
        return lease.key in self.references and active == len(self.references)

    def release_shared(self, lease, pair, remaining):
        self.event("release-shared")
        assert remaining == len(self.references) - 1
        assert self.calls[-2] == "remove-runner"
        self.references.remove(lease.key)
        self.release_counts.append(remaining)
        return True


class SharedLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.backend = SharedFixture()
        self.pair = core.SharedPair("1" * 32, "2" * 64, "3" * 64, "4" * 64,
                                    "5" * 64, "6" * 64, 7, SHARED_DECISION["id"],
                                    SHARED_DECISION["owner"], True)
        self.contract = core.Contract("sha256:" + "1" * 64, "2" * 40, IMAGE, "4" * 64, 500,
                                      writable_qualified=True, network_qualified=True,
                                      network_scope="shared-workload-pair", runtime_kind="ephemeral-jit-readonly",
                                      shared_pair=self.pair)
        self.pool = core.Pool(self.backend, self.contract, stop_at=1000)

    def launch(self, key="a" * 32, **overrides):
        args = {"now": 100, "main_sha": "2" * 40, "job_repository": "M-TechLabs/MJobs",
                "from_fork": False, "job_receipt_sha256": key * 2}
        args.update(overrides)
        return self.pool.launch(key, **args)

    def test_two_jobs_share_pair_release_refs_without_network_deletion(self):
        first, second = self.launch(), self.launch("b" * 32)
        self.assertEqual(first.network_id, second.network_id)
        self.assertEqual(len(self.backend.references), 2)
        self.backend.exit = 0
        self.pool.tick(now=101)
        self.assertEqual(self.backend.release_counts, [1, 0])
        self.assertEqual(self.backend.references, set())
        self.assertNotIn("network", self.backend.calls)
        self.assertNotIn("remove-network", self.backend.calls)
        self.assertEqual(first.phase, "removed")
        self.assertEqual(second.phase, "removed")
        self.assertEqual(asdict(validate(asdict(first))), asdict(first))

    def test_unapproved_decision_and_missing_receipts_refused(self):
        for change in ({"decision_id": "unreviewed"}, {"peer_access_accepted": False},
                       {"owner": "other"}, {"operator_release_sha256": ""},
                       {"ownership_receipt_sha256": ""}, {"runner_group_id": True},
                       {"egress_network_id": self.pair.network_id}):
            with self.subTest(change=change), self.assertRaises(core.Held):
                self.pool.contract = replace(self.contract, shared_pair=replace(self.pair, **change))
                self.launch()
        self.assertEqual(self.backend.calls, [])

    def test_fork_other_repository_and_missing_attribution_refused(self):
        for change in ({"from_fork": True}, {"from_fork": None}, {"from_fork": 0},
                       {"job_repository": "other/repo"}, {"job_repository": None},
                       {"job_receipt_sha256": None}):
            with self.subTest(change=change), self.assertRaises(core.Held):
                self.launch(**change)
        self.assertEqual(self.backend.calls, [])

    def test_duplicate_job_receipt_cannot_admit(self):
        self.launch()
        with self.assertRaises(core.Held):
            self.launch("b" * 32, job_receipt_sha256="a" * 64)
        self.assertEqual(len(self.backend.references), 1)

    def test_acquire_ambiguity_quarantines_intent(self):
        self.backend.failure = "acquire-shared"
        with self.assertRaises(core.Held):
            self.launch()
        self.assertTrue(self.pool.blocked)
        self.assertEqual(self.backend.journal[-1]["shared_pair"], asdict(self.pair))
        self.assertEqual(self.backend.journal[-1]["phase"], "quarantined")
        self.assertNotIn("container", self.backend.calls)

    def test_release_ambiguity_keeps_reference_and_blocks_refill(self):
        self.launch()
        self.backend.exit = 0
        self.backend.failure = "release-shared"
        with self.assertRaises(core.Held):
            self.pool.tick(now=101)
        self.assertEqual(len(self.backend.references), 1)
        self.assertTrue(self.pool.blocked)
        self.assertNotIn("remove-network", self.backend.calls)
        with self.assertRaises(core.Held):
            self.launch("b" * 32)

    def test_unexpected_refcount_quarantines_before_poll_or_cleanup(self):
        self.launch()
        self.backend.references.add("unexpected-member")
        with self.assertRaises(core.Held):
            self.pool.tick(now=101)
        self.assertTrue(self.pool.blocked)
        self.assertNotIn("poll", self.backend.calls)
        self.assertNotIn("remove-container", self.backend.calls)

    def test_timeout_releases_reference_after_owned_runner_cleanup(self):
        self.launch()
        self.pool.tick(now=1000)
        self.assertEqual(self.pool.leases["a" * 32].result, 124)
        self.assertEqual(self.backend.release_counts, [0])

    def test_restart_unfinished_shared_lease_blocks_replay(self):
        lease = self.launch()
        backend = SharedFixture()
        backend.recovered = [lease]
        pool = core.Pool(backend, self.contract, stop_at=1000)
        self.assertTrue(pool.blocked)
        self.assertEqual(backend.calls, [])

    def test_more_than_two_shared_slots_need_new_decision(self):
        with self.assertRaises(core.Held):
            core.Pool(self.backend, self.contract, slots=4, stop_at=1000)

    def test_scope_or_network_drift_never_deletes_shared_resources(self):
        for drift in ("scope", "network"):
            with self.subTest(drift=drift):
                self.setUp()
                lease = self.launch()
                if drift == "scope":
                    self.pool.contract = replace(self.contract, network_scope="per-job")
                else:
                    lease.network_id = "9" * 64
                with self.assertRaises(core.Held):
                    self.pool.tick(now=101)
                self.assertNotIn("poll", self.backend.calls)
                self.assertNotIn("remove-network", self.backend.calls)
                self.assertTrue(self.pool.blocked)


if __name__ == "__main__":
    unittest.main()
