from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from tools.verification import deliverables

SPEC = "# 294. REQUIRED DELIVERABLES\n\n1. Alpha.\n2. Beta.\n\n# 295. NEXT\n"


def _row(number, title, requirements, **changes):
    row = {"number": number, "title": title, "requirements": requirements,
           "paths": ["src"], "tests": ["tests/test_a.py"], "open_gaps": [],
           "owning_issues": []}
    row.update(changes)
    return row


class DeliverableMapTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "src").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("", encoding="utf-8")
        (self.root / "proof.json").write_text("{}", encoding="utf-8")
        self.matrix = {"requirements": [
            {"requirement_id": "MJ-REQ-001", "result": "PASS", "evidence": ["proof.json"]},
            {"requirement_id": "MJ-REQ-002", "result": "NOT_RUN"},
            {"requirement_id": "MJ-REQ-294", "result": "PARTIAL"},
        ]}

    def assess(self, rows, excluded=None):
        manifest = {"schema_version": 1, "requirement": "MJ-REQ-294", "issue": 295,
                    "excluded_requirements": (
                        {"MJ-REQ-002": "Outside the list."} if excluded is None else excluded),
                    "deliverables": rows}
        return deliverables.assess(
            self.root, manifest, deliverables.required_titles(SPEC), self.matrix)

    def test_disposition_follows_canonical_results(self):
        report = self.assess([
            _row(1, "Alpha", ["MJ-REQ-001"]),
            _row(2, "Beta", ["MJ-REQ-001", "MJ-REQ-002"], owning_issues=[2]),
        ], excluded={})
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["counts"], {"PASS": 1, "PARTIAL": 1, "NOT_RUN": 0})
        self.assertEqual(report["deliverables"][1]["blocking"], ["MJ-REQ-002:NOT_RUN"])

    def test_pass_without_tests_or_evidence_fails(self):
        changes = {
            "no tests": ({"tests": []}, ["proof.json"]),
            "no evidence": ({}, []),
            "missing evidence file": ({}, ["gone.json"]),
            "prose evidence": ({}, ["ran the tests"]),
            "evidence outside repository": ({}, ["../proof.json"]),
        }
        for name, (change, evidence) in changes.items():
            with self.subTest(name):
                self.matrix["requirements"][0]["evidence"] = evidence
                report = self.assess([
                    _row(1, "Alpha", ["MJ-REQ-001"], owning_issues=[1], **change),
                    _row(2, "Beta", ["MJ-REQ-001"], owning_issues=[2], **change),
                ], excluded={})
                self.assertFalse(report["valid"])
                self.assertEqual(report["counts"]["PASS"], 0)

    def test_open_gap_blocks_pass(self):
        report = self.assess([
            _row(1, "Alpha", ["MJ-REQ-001"],
                 open_gaps=["Recovery is not proved."], owning_issues=[1]),
            _row(2, "Beta", ["MJ-REQ-001"], tests=[],
                 open_gaps=["No test yet."], owning_issues=[2]),
        ])
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["counts"], {"PASS": 0, "PARTIAL": 2, "NOT_RUN": 0})
        self.assertEqual(report["without_tests"], [2])

    def test_omitted_non_pass_requirement_fails(self):
        rows = [_row(1, "Alpha", ["MJ-REQ-001"]), _row(2, "Beta", ["MJ-REQ-001"])]
        for name, excluded in {"omitted": {}, "no reason": {"MJ-REQ-002": " "},
                               "unknown": {"MJ-REQ-002": "Why.", "MJ-REQ-999": "Why."},
                               "also mapped": {"MJ-REQ-002": "Why.", "MJ-REQ-001": "Why."}}.items():
            with self.subTest(name):
                self.assertFalse(self.assess(rows, excluded=excluded)["valid"])

    def test_complete_only_when_every_requirement_passes(self):
        report = self.assess([_row(1, "Alpha", ["MJ-REQ-001"]),
                              _row(2, "Beta", ["MJ-REQ-001"])])
        self.assertTrue(report["complete"])

    def test_stale_or_unsafe_entries_are_invalid(self):
        cases = {
            "title differs": {"title": "Renamed"},
            "missing path": {"paths": ["gone"]},
            "escaping path": {"paths": ["../src"]},
            "missing test": {"tests": ["tests/test_gone.py"]},
            "non-test file": {"tests": ["src"]},
            "unknown requirement": {"requirements": ["MJ-REQ-999"]},
            "self reference": {"requirements": ["MJ-REQ-294"]},
            "no requirement": {"requirements": []},
            "extra status field": {"result": "PASS"},
        }
        for name, change in cases.items():
            with self.subTest(name):
                report = self.assess([
                    _row(1, "Alpha", ["MJ-REQ-001"]),
                    {**_row(2, "Beta", ["MJ-REQ-001"]), **change},
                ])
                self.assertFalse(report["valid"])
                self.assertFalse(report["complete"])

    def test_missing_row_is_rejected(self):
        with self.assertRaises(ValueError):
            self.assess([_row(1, "Alpha", ["MJ-REQ-001"])])

    def test_owning_issues_must_match_disposition(self):
        cases = {
            "missing on partial": {
                "rows": [_row(1, "Alpha", ["MJ-REQ-001"]),
                         _row(2, "Beta", ["MJ-REQ-002"], open_gaps=["Still open."])],
                "excluded": {},
            },
            "present on pass": {
                "rows": [_row(1, "Alpha", ["MJ-REQ-001"], owning_issues=[1]),
                         _row(2, "Beta", ["MJ-REQ-002"], open_gaps=["Still open."],
                              owning_issues=[2])],
                "excluded": {},
            },
            "non-positive": {
                "rows": [_row(1, "Alpha", ["MJ-REQ-001"]),
                         _row(2, "Beta", ["MJ-REQ-002"], open_gaps=["Still open."],
                              owning_issues=[0])],
                "excluded": {},
            },
            "boolean": {
                "rows": [_row(1, "Alpha", ["MJ-REQ-001"]),
                         _row(2, "Beta", ["MJ-REQ-002"], open_gaps=["Still open."],
                              owning_issues=[True])],
                "excluded": {},
            },
            "duplicate": {
                "rows": [_row(1, "Alpha", ["MJ-REQ-001"]),
                         _row(2, "Beta", ["MJ-REQ-002"], open_gaps=["Still open."],
                              owning_issues=[2, 2])],
                "excluded": {},
            },
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.assertFalse(self.assess(case["rows"], excluded=case["excluded"])["valid"])


class RepositoryManifestTests(unittest.TestCase):
    def test_checked_in_manifest_covers_all_seventy_deliverables(self):
        report = deliverables.load(deliverables.ROOT)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["deliverables"]), 70)

    def test_areas_the_issue_checklist_keeps_open_are_not_pass(self):
        still_open = {3, 4, 7, 8, 10, 11, 12, 17, 27, 28, 34, 36, 37, 38, 39, 41, 42,
                      48, 51, 52, 56, 58, 67}
        report = deliverables.load(deliverables.ROOT)
        passed = {item["number"] for item in report["deliverables"]
                  if item["disposition"] == "PASS"}
        self.assertEqual(passed & still_open, set())

    def test_verified_deliverables_are_accepted_and_unproven_rows_name_owners(self):
        expected_new = {5, 6, 9, 13, 20, 21, 29, 57, 59, 68, 69}
        report = deliverables.load(deliverables.ROOT)
        passed = {item["number"] for item in report["deliverables"]
                  if item["disposition"] == "PASS"}
        self.assertTrue(expected_new <= passed)
        for item in report["deliverables"]:
            if item["disposition"] == "PASS":
                self.assertEqual(item["open_gaps"], [])
                self.assertEqual(item["owning_issues"], [])
            else:
                self.assertTrue(item["open_gaps"])
                self.assertTrue(item["owning_issues"])

    def test_close_gate_exit_code_matches_completeness(self):
        report = deliverables.load(deliverables.ROOT)
        with redirect_stdout(io.StringIO()) as output:
            code = deliverables.main(["--json", "--require-complete"])
        self.assertEqual(json.loads(output.getvalue()), report)
        self.assertEqual(code, 0 if report["complete"] else 2)


if __name__ == "__main__":
    unittest.main()
