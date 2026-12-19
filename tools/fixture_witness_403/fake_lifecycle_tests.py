"""In-process fake lifecycle tests for the dormant #403 witness source.

Not collected by default and not executed by this change. A reviewer may run it
with `python -I -m unittest tools.fixture_witness_403.fake_lifecycle_tests`; it uses
only in-memory fakes and never starts Docker, Redis or a process.
"""
import unittest

from tools.fixture_witness_403 import lifecycle, pins

RUN = "0123456789abcdef0123456789abcdef"
PINNED_RUNNER = {"status": "PINNED", "digest": "sha256:" + "a" * 64}


def good_preflight(**overrides):
    kwargs = dict(
        archive_sha256=pins.ARCHIVE_SHA256, archive_bytes=pins.ARCHIVE_BYTES,
        manifest_sha256=pins.ARCHIVE_MANIFEST_SHA256, image_id=pins.REDIS_IMAGE_ID,
        selector=pins.SELECTOR, runner=PINNED_RUNNER,
    )
    kwargs.update(overrides)
    return kwargs


class FakeEngine:
    """Records calls and holds an in-memory container table; no real engine."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    def run(self, args):
        self.calls.append(list(args))

    def remove(self, ids):
        self.calls.append(["rm", *ids])
        self.rows = [row for row in self.rows if row["Id"] not in ids]


class PreflightTests(unittest.TestCase):
    def test_runner_pending_fails_closed(self):
        with self.assertRaises(lifecycle.WitnessRefused):
            lifecycle.preflight(**good_preflight(runner=pins.RUNNER_DEPENDENCY))

    def test_all_pins_matching_with_pinned_runner_passes(self):
        self.assertTrue(lifecycle.preflight(**good_preflight()))

    def test_each_pin_mismatch_refuses(self):
        cases = [
            {"archive_sha256": "0" * 64},
            {"archive_bytes": pins.ARCHIVE_BYTES + 1},
            {"manifest_sha256": "1" * 64},
            {"image_id": "redis:7"},
            {"image_id": "sha256:" + "b" * 64},
            {"selector": pins.SELECTOR + "_other"},
        ]
        for override in cases:
            with self.subTest(override=override), self.assertRaises(lifecycle.WitnessRefused):
                lifecycle.preflight(**good_preflight(**override))


class PlanTests(unittest.TestCase):
    def test_run_id_must_be_lowercase_hex(self):
        for bad in ("", "ABCDEF" * 5 + "AB", "short", "0123456789abcdef0123456789abcdeg"):
            with self.subTest(run=bad), self.assertRaises(lifecycle.WitnessRefused):
                lifecycle.new_plan(bad, 1000)

    def test_ttl_windows(self):
        plan = lifecycle.new_plan(RUN, 1000)
        self.assertEqual(plan["expiry"], 1000 + pins.TTL_SECONDS)
        self.assertEqual(lifecycle.ttl_state(plan["reserve_start"] - 1, plan), "ACTIVE")
        self.assertEqual(lifecycle.ttl_state(plan["reserve_start"], plan), "RESERVE")
        self.assertEqual(lifecycle.ttl_state(plan["expiry"], plan), "EXPIRED")


class RedisArgsTests(unittest.TestCase):
    def setUp(self):
        self.args = lifecycle.redis_run_args(lifecycle.new_plan(RUN, 1000))

    def test_isolation_flags_present(self):
        for flag in ("--pull", "--network", "--read-only", "--cap-drop", "--security-opt", "--restart"):
            self.assertIn(flag, self.args)
        self.assertEqual(self.args[self.args.index("--pull") + 1], "never")
        self.assertEqual(self.args[self.args.index("--network") + 1], "none")
        self.assertEqual(self.args[self.args.index("--restart") + 1], "no")

    def test_no_host_ports_volumes_or_privilege(self):
        for forbidden in ("-p", "--publish", "-v", "--volume", "--mount", "--privileged", "--network=host"):
            self.assertNotIn(forbidden, self.args)
        self.assertNotIn("--rm", self.args)

    def test_image_by_immutable_id_and_persistence_off(self):
        self.assertIn(pins.REDIS_IMAGE_ID, self.args)
        self.assertNotIn(pins.REDIS_IMAGE_REF, self.args)
        tail = self.args[self.args.index("redis-server"):]
        self.assertEqual(tail[tail.index("--save") + 1], "")
        self.assertEqual(tail[tail.index("--appendonly") + 1], "no")
        self.assertEqual(tail[tail.index("--dir") + 1], "/data")

    def test_labels_on_every_run(self):
        plan = lifecycle.new_plan(RUN, 1000)
        for key, value in plan["labels"].items():
            self.assertIn(key + "=" + value, self.args)


class ReadbackTests(unittest.TestCase):
    def test_readback_must_match_persistence_off(self):
        self.assertTrue(lifecycle.verify_readback({"appendonly": "no", "save": "", "dir": "/data"}))
        with self.assertRaises(lifecycle.WitnessRefused):
            lifecycle.verify_readback({"appendonly": "yes", "save": "", "dir": "/data"})
        with self.assertRaises(lifecycle.WitnessRefused):
            lifecycle.verify_readback({"appendonly": "no", "save": "900 1", "dir": "/data"})


class RunnerTests(unittest.TestCase):
    def test_runner_args_refused_while_pending(self):
        plan = lifecycle.new_plan(RUN, 1000)
        with self.assertRaises(lifecycle.WitnessRefused):
            lifecycle.runner_run_args(plan, pins.RUNNER_DEPENDENCY)

    def test_runner_joins_redis_namespace_when_pinned(self):
        plan = lifecycle.new_plan(RUN, 1000)
        args = lifecycle.runner_run_args(plan, PINNED_RUNNER)
        self.assertEqual(args[args.index("--network") + 1], "container:" + plan["redis_name"])
        self.assertNotIn("--publish", args)


class OwnershipCleanupTests(unittest.TestCase):
    def setUp(self):
        self.plan = lifecycle.new_plan(RUN, 1000)
        self.owned = {
            "Id": "a" * 64, "Name": "/" + self.plan["redis_name"], "Labels": dict(self.plan["labels"]),
        }

    def test_cleanup_targets_only_owned_rows(self):
        other = {"Id": "b" * 64, "Name": "/unrelated", "Labels": {"com.docker.compose.project": "mjobs"}}
        self.assertEqual(lifecycle.cleanup_targets([self.owned], self.plan), ["a" * 64])
        self.assertEqual(lifecycle.cleanup_targets([], self.plan), [])
        with self.assertRaises(lifecycle.WitnessRefused):
            lifecycle.cleanup_targets([self.owned, other], self.plan)

    def test_label_or_name_mismatch_refused(self):
        bad_owner = dict(self.owned, Labels=dict(self.plan["labels"], **{pins.LABEL_OWNER: "someone-else"}))
        bad_name = dict(self.owned, Name="/mjobs-403-witness-redis-ffffffffffffffffffffffffffffffff")
        bad_run = dict(self.owned, Labels=dict(self.plan["labels"], **{pins.LABEL_RUN: "f" * 32}))
        for row in (bad_owner, bad_name, bad_run):
            with self.subTest(row=row["Name"]), self.assertRaises(lifecycle.WitnessRefused):
                lifecycle.cleanup_targets([row], self.plan)

    def test_duplicate_identity_refused(self):
        with self.assertRaises(lifecycle.WitnessRefused):
            lifecycle.cleanup_targets([self.owned, dict(self.owned)], self.plan)

    def test_fake_engine_removes_only_owned_ids(self):
        engine = FakeEngine(rows=[self.owned, {"Id": "c" * 64, "Name": "/x", "Labels": {}}])
        ids = lifecycle.cleanup_targets([row for row in engine.rows if row["Id"] == "a" * 64], self.plan)
        engine.remove(ids)
        self.assertEqual([row["Id"] for row in engine.rows], ["c" * 64])
        self.assertEqual(engine.calls, [["rm", "a" * 64]])


class SelectorTests(unittest.TestCase):
    def test_selector_is_exact_single_node(self):
        self.assertEqual(pins.SELECTOR.count("::"), 2)
        self.assertTrue(pins.SELECTOR.endswith("test_rq_timeout_signal_maps_to_durable_discover_failure"))


if __name__ == "__main__":
    unittest.main()
