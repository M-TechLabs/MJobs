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
           "paths": ["src"], "tests": ["tests/test_a.py"]}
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
        self.matrix = {"requirements": [
            {"requirement_id": "MJ-REQ-001", "result": "PASS"},
            {"requirement_id": "MJ-REQ-002", "result": "NOT_RUN"},
            {"requirement_id": "MJ-REQ-294", "result": "PARTIAL"},
        ]}

    def assess(self, rows):
        manifest = {"schema_version": 1, "requirement": "MJ-REQ-294", "issue": 295,
                    "deliverables": rows}
        return deliverables.assess(
            self.root, manifest, deliverables.required_titles(SPEC), self.matrix)

    def test_disposition_follows_canonical_results(self):
        report = self.assess([
            _row(1, "Alpha", ["MJ-REQ-001"]),
            _row(2, "Beta", ["MJ-REQ-001", "MJ-REQ-002"], tests=[]),
        ])
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["counts"], {"PASS": 1, "PARTIAL": 1, "NOT_RUN": 0})
        self.assertEqual(report["deliverables"][1]["blocking"], ["MJ-REQ-002:NOT_RUN"])
        self.assertEqual(report["without_tests"], [2])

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


class RepositoryManifestTests(unittest.TestCase):
    def test_checked_in_manifest_covers_all_seventy_deliverables(self):
        report = deliverables.load(deliverables.ROOT)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["deliverables"]), 70)

    def test_close_gate_exit_code_matches_completeness(self):
        report = deliverables.load(deliverables.ROOT)
        with redirect_stdout(io.StringIO()) as output:
            code = deliverables.main(["--json", "--require-complete"])
        self.assertEqual(json.loads(output.getvalue()), report)
        self.assertEqual(code, 0 if report["complete"] else 2)


if __name__ == "__main__":
    unittest.main()
