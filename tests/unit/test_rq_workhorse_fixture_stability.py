"""Portable retry controls for the owned RQ process-tree inventory."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.integration import rq_workhorse_fixture as fixture


class StableDescendantInventoryTests(unittest.TestCase):
    def test_retries_transient_identity_transition_without_retaining_partial_snapshot(self):
        owned = SimpleNamespace(pid=10, parent=1, group=10, session=10, started=1, state="S")
        calls = []

        def flaky(parent):
            calls.append(parent)
            if len(calls) == 1:
                raise RuntimeError("Process identity changed during descendant inventory")
            return [owned]

        with patch.object(fixture, "descendants", side_effect=flaky):
            self.assertEqual(fixture.stable_descendants(owned), [owned])
        self.assertEqual(len(calls), 2)

    def test_retries_incomplete_inventory_and_bounds_persistent_transitions(self):
        owned = SimpleNamespace(pid=10, parent=1, group=10, session=10, started=1, state="S")
        with patch.object(fixture, "descendants",
                          side_effect=fixture.IncompleteInventory("process exited")) as descendants:
            with self.assertRaises(fixture.IncompleteInventory):
                fixture.stable_descendants(owned, attempts=3, delay=0)
        self.assertEqual(descendants.call_count, 3)

    def test_does_not_retry_unrelated_ownership_errors(self):
        owned = SimpleNamespace(pid=10, parent=1, group=10, session=10, started=1, state="S")
        with patch.object(fixture, "descendants",
                          side_effect=RuntimeError("unexpected ownership error")) as descendants:
            with self.assertRaisesRegex(RuntimeError, "unexpected ownership error"):
                fixture.stable_descendants(owned, attempts=3, delay=0)
        self.assertEqual(descendants.call_count, 1)


if __name__ == "__main__":
    unittest.main()
