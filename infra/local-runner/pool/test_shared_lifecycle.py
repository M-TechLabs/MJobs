"""Synthetic shared-pair receipt/refcount contracts; no live resource actions."""
import unittest
from dataclasses import asdict, replace

from journal import validate
from lifecycle import Held
from proxy_contract import IMAGE, SHARED_DECISION
from test_lifecycle import FixtureAdapter, core


class SharedFixture(FixtureAdapter):
    def __init__(self):
        super().__init__()
        self.references = set()
        self.release_counts = []
        self.attribution = "assigned"

    def attribute_job(self, lease):
        self.event("attribute-job")
        return lease.key * 2 if self.attribution == "assigned" else self.attribution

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
        args = {"now": 100, "main_sha": "2" * 40}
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

    def test_assignment_is_nullable_until_runner_online(self):
        self.backend.attribution = None
        lease = self.launch()
        self.assertIsNone(lease.job_receipt_sha256)
        self.assertEqual(asdict(validate(asdict(lease))), asdict(lease))
        self.pool.tick(now=101)
        self.assertEqual(lease.phase, "running")
        self.backend.attribution = "assigned"
        self.pool.tick(now=102)
        self.assertEqual(lease.job_receipt_sha256, "a" * 64)
        self.assertLess(self.backend.calls.index("stdin"), self.backend.calls.index("attribute-job"))

    def test_missing_attribution_at_exit_or_timeout_quarantines(self):
        for result, now in ((0, 101), (None, 1000)):
            with self.subTest(result=result):
                self.setUp()
                self.backend.attribution = None
                lease = self.launch()
                self.backend.exit = result
                with self.assertRaises(core.Held):
                    self.pool.tick(now=now)
                self.assertEqual(lease.phase, "quarantined")
                self.assertNotIn("remove-container", self.backend.calls)
                self.assertTrue(self.backend.references)
                lease.phase = "removed"
                with self.assertRaises(Held):
                    validate(asdict(lease))

    def test_adapter_refusal_quarantines_before_poll(self):
        self.launch()
        self.backend.failure = "attribute-job"
        with self.assertRaises(core.Held):
            self.pool.tick(now=101)
        self.assertTrue(self.pool.blocked)
        self.assertNotIn("poll", self.backend.calls)

    def test_duplicate_or_changed_attribution_quarantines(self):
        self.launch()
        self.launch("b" * 32)
        self.backend.attribution = "a" * 64
        with self.assertRaises(core.Held):
            self.pool.tick(now=101)
        self.assertTrue(self.pool.blocked)
        for value in (None, "c" * 64, "invalid"):
            with self.subTest(value=value):
                self.setUp()
                self.launch()
                self.pool.tick(now=101)
                self.backend.attribution = value
                with self.assertRaises(core.Held):
                    self.pool.tick(now=102)
                self.assertTrue(self.pool.blocked)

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
