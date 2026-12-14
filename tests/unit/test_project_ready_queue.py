"""Synthetic, offline regression tests for Project-first Ready intake."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import unittest

from tools.verification.project_ready_queue import (
    OwnershipRace, SourceError, _field_value, evaluate, live_owners,
    project_items_query, reconcile_owner_inventory,
)
from unittest.mock import patch


NOW = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)


def snapshot():
    return {
        "schema_version": 1,
        "generated_at": NOW.isoformat(),
        "project_complete": True,
        "issues_complete": True,
        "owners_complete": True,
        "project_items": [
            {"issue_number": 12, "repository": "MulattoTech/MJobs", "status": "Ready",
             "priority": "P1", "area": "matching", "category": "feature"},
            {"issue_number": 10, "repository": "MulattoTech/MJobs", "status": "Ready",
             "priority": "P0", "area": "data", "category": "feature"},
        ],
        "issues": [
            {"number": 10, "state": "open", "title": "P0 issue", "labels": ["priority:P0"], "blocked_by": [],
             "sub_issues": [], "hierarchy_complete": True},
            {"number": 12, "state": "open", "title": "P1 issue", "labels": ["priority:P1"], "blocked_by": [],
             "sub_issues": [], "hierarchy_complete": True},
        ],
        "open_pull_requests": [],
        "owners": [],
    }


class ProjectReadyQueueTests(unittest.TestCase):
    def test_frozen_positive_fixture_is_deterministic_and_pilot_scoped(self):
        fixture = Path(__file__).parents[1] / "fixtures" / "project_ready_queue_positive.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        result = evaluate(data, now=NOW, pilot=True, pilot_issues={10, 12})
        self.assertEqual(result["state"], "READY")
        self.assertEqual([item["issue"] for item in result["candidates"]], [10, 12])
        self.assertEqual(result["rejected_ready_cards"], [
            {"issue": 13, "reasons": ["outside authorized pilot membership"]}
        ])
        self.assertEqual(result["authorization"], "none; /goal alone does not authorize implementation")

    def test_documented_offline_command_matches_bounded_expected_output(self):
        root = Path(__file__).parents[2]
        result = subprocess.run([
            sys.executable, "-m", "tools.verification.project_ready_queue",
            "--snapshot", "tests/fixtures/project_ready_queue_positive.json",
            "--now", "2026-12-14T18:00:00Z", "--pilot", "--pilot-issue", "10",
            "--pilot-issue", "12", "--dry-run",
        ], cwd=root, text=True, encoding="utf-8", errors="replace", capture_output=True,
           timeout=15, check=False)
        expected = (root / "tests/fixtures/project_ready_queue_positive.expected.json").read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected.rstrip("\n") + "\n")
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 3000)

    def test_rest_custom_field_query_is_repeatable_and_percent_encoded(self):
        query = project_items_query([424527177, 424528328])
        self.assertEqual(query, "per_page=100&fields%5B%5D=424527177&fields%5B%5D=424528328")
        self.assertEqual(_field_value([{"name": "Status", "value": {"name": {"raw": "Ready"}}}], "Status"), "Ready")
        self.assertEqual(_field_value([{"name": "Area", "value": {"raw": "matching"}}], "Area"), "matching")

    def test_candidate_specific_inventory_ignores_known_unrelated_fleet_churn(self):
        reconcile_owner_inventory({"old": {701}}, {"new": {702}}, {389})
        with self.assertRaises(OwnershipRace):
            reconcile_owner_inventory({"old": {389}}, {}, {389})
        with self.assertRaises(OwnershipRace):
            reconcile_owner_inventory({}, {"new": {389}}, {389})

    def test_ownership_inventory_gets_two_bounded_retries(self):
        with patch("tools.verification.project_ready_queue._live_owners_once",
                   side_effect=[OwnershipRace("race one"), OwnershipRace("race two"), []]) as read:
            self.assertEqual(live_owners({389}), [])
        self.assertEqual(read.call_count, 3)
        with patch("tools.verification.project_ready_queue._live_owners_once",
                   side_effect=OwnershipRace("still changing")) as read:
            with self.assertRaisesRegex(SourceError, "after two retries"):
                live_owners({389})
        self.assertEqual(read.call_count, 3)

    def test_deterministic_priority_then_issue_ranking_and_cap(self):
        data = snapshot()
        for n in range(13, 20):
            data["project_items"].append({"issue_number": n, "repository": "MulattoTech/MJobs",
                "status": "Ready", "priority": "P1", "area": "matching", "category": "feature"})
            data["issues"].append({"number": n, "state": "open", "title": str(n), "labels": ["priority:P1"], "blocked_by": [],
                "sub_issues": [], "hierarchy_complete": True})
        result = evaluate(data, now=NOW)
        self.assertEqual([c["issue"] for c in result["candidates"]], [10, 12, 13, 14, 15])
        self.assertEqual(result["candidate_count"], 9)

    def test_safe_empty_queue_is_valid(self):
        data = snapshot()
        data["project_items"][0]["status"] = "Todo"
        data["project_items"][1]["status"] = "In Progress"
        self.assertEqual(evaluate(data, now=NOW)["state"], "EMPTY")

    def test_missing_project_fields_are_source_failure_not_empty(self):
        data = snapshot()
        del data["project_items"][0]["status"]
        with self.assertRaises(SourceError):
            evaluate(data, now=NOW)

    def test_pilot_membership_is_required_and_limits_results(self):
        data = snapshot()
        with self.assertRaisesRegex(SourceError, "authorized issue membership"):
            evaluate(data, now=NOW, pilot=True)
        result = evaluate(data, now=NOW, pilot=True, pilot_issues={12})
        self.assertEqual([c["issue"] for c in result["candidates"]], [12])

    def test_duplicate_claim_or_overlapping_active_owner_blocks_candidate(self):
        data = snapshot()
        data["open_pull_requests"] = [{"number": 90, "issue_numbers": [10]}]
        data["owners"] = [{"issue_numbers": [12], "active": True, "fresh": True, "ambiguous": False}]
        result = evaluate(data, now=NOW)
        self.assertEqual(result["candidates"], [])
        self.assertIn("related open PR #90", result["rejected_ready_cards"][0]["reasons"])
        self.assertIn("overlapping active owner", result["rejected_ready_cards"][1]["reasons"])

    def test_stale_or_incomplete_owner_evidence_fails_closed(self):
        data = snapshot()
        data["owners_complete"] = False
        with self.assertRaisesRegex(SourceError, "ownership evidence"):
            evaluate(data, now=NOW)
        data["owners_complete"] = True
        data["owners"] = [{"issue_numbers": [10], "active": False, "fresh": False, "ambiguous": False}]
        self.assertEqual(evaluate(data, now=NOW)["candidates"][0]["issue"], 12)
        self.assertIn("stale ownership evidence", evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"])

    def test_open_and_unknown_dependencies_block(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "open", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        self.assertIn("blocked by open issue #44", evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"])
        data["issues"][0]["blocked_by"] = [999]
        result = evaluate(data, now=NOW)
        self.assertIn("unknown or incomplete dependency", result["rejected_ready_cards"][0]["reasons"])

    def test_transitive_open_dependency_blocks_closed_prerequisite(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "closed", "duplicate": False,
            "blocked_by": [45], "sub_issues": [], "hierarchy_complete": True})
        data["issues"].append({"number": 45, "state": "open", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        result = evaluate(data, now=NOW)
        self.assertIn("blocked by open issue #45", result["rejected_ready_cards"][0]["reasons"])

    def test_closed_unclassified_prerequisite_is_not_assumed_complete(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "closed", "duplicate": None,
            "blocked_by": [], "sub_issues": [], "hierarchy_complete": True})
        result = evaluate(data, now=NOW)
        self.assertIn("unknown duplicate classification for closed prerequisite #44",
                      result["rejected_ready_cards"][0]["reasons"])

    def test_dependency_cycles_block_each_cycle_member(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [12]
        data["issues"][1]["blocked_by"] = [10]
        self.assertTrue(all("dependency cycle" in row["reasons"]
                            for row in evaluate(data, now=NOW)["rejected_ready_cards"]))

    def test_incomplete_hierarchy_and_unknown_sub_issue_block(self):
        data = snapshot()
        data["issues"][0]["hierarchy_complete"] = False
        data["issues"][1]["sub_issues"] = [999]
        reasons = [row["reasons"] for row in evaluate(data, now=NOW)["rejected_ready_cards"]]
        self.assertIn("incomplete or ambiguous issue hierarchy", reasons[0])
        self.assertIn("unknown or incomplete sub-issue", reasons[1])

    def test_native_parent_and_child_hierarchy_must_agree(self):
        data = snapshot()
        data["project_items"][0]["parent_issue"] = 40
        data["issues"].append({"number": 40, "state": "open", "labels": [], "blocked_by": [],
            "sub_issues": [10], "hierarchy_complete": True})
        self.assertEqual(evaluate(data, now=NOW)["candidates"][0]["issue"], 10)
        data["issues"][2]["sub_issues"] = []
        result = evaluate(data, now=NOW)
        self.assertIn("parent and sub-issue hierarchy evidence disagrees",
                      result["rejected_ready_cards"][0]["reasons"])

    def test_closed_duplicate_requires_verified_current_replacement(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "closed", "duplicate": True,
            "replacement": 45, "replacement_evidence": {"verified": True,
            "source_sha": "new", "current_sha": "new"}, "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        data["issues"].append({"number": 45, "state": "closed", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True})
        self.assertEqual(evaluate(data, now=NOW)["candidates"][0]["issue"], 10)
        data["issues"][2]["replacement_evidence"]["source_sha"] = "old"
        reasons = evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"]
        self.assertTrue(any("lacks a verified current replacement" in reason for reason in reasons))

    def test_merged_pr_does_not_make_an_open_dependency_complete(self):
        data = snapshot()
        data["issues"][0]["blocked_by"] = [44]
        data["issues"].append({"number": 44, "state": "open", "blocked_by": [],
            "sub_issues": [], "hierarchy_complete": True,
            "merged_pr": {"state": "merged", "head_sha": "abc", "current_sha": "abc"}})
        self.assertIn("blocked by open issue #44", evaluate(data, now=NOW)["rejected_ready_cards"][0]["reasons"])

    def test_snapshot_and_owner_freshness_boundaries(self):
        data = snapshot()
        data["generated_at"] = "2026-12-14T17:49:59+00:00"
        with self.assertRaisesRegex(SourceError, "stale"):
            evaluate(data, now=NOW)
        data = snapshot()
        data["project_complete"] = False
        with self.assertRaisesRegex(SourceError, "incomplete paginated"):
            evaluate(data, now=NOW)

    def test_incomplete_pr_linkage_fails_closed(self):
        data = snapshot()
        data["open_pull_requests"] = [{"number": 9}]
        with self.assertRaisesRegex(SourceError, "pull request linkage"):
            evaluate(data, now=NOW)


if __name__ == "__main__":
    unittest.main()
