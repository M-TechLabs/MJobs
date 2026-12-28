"""Malformed progress journals fail cleanly in record and validate CLI paths."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.verification import progress


SENTINEL = "SENSITIVE_JOURNAL_SENTINEL"
ENTRY = {
    "milestone_id": "MJ008-READBACK-1",
    "timestamp": "2026-12-27T18:00:00Z",
    "current_phase": "VERIFYING",
    "completed_steps": ["Persisted isolated progress record"],
    "files_added": ["docs/evidence/checkpoint.json"],
    "files_modified": ["planning/IMPLEMENTATION_STATE.json"],
    "tests_completed": ["Isolated journal CLI exact readback"],
    "tests_remaining": ["Physical host restart and power-loss durability"],
    "migrations_applied": ["none"],
    "live_integrations_tested": ["Synthetic local CLI only"],
    "known_errors": ["none"],
    "known_limitations": ["Synthetic temporary journal only"],
    "last_safe_checkpoint": {
        "git_commit": "a" * 40,
        "evidence_path": "docs/evidence/checkpoint.json",
    },
}


class ProgressJournalMalformedCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mjobs-journal-malformed-008-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "planning").mkdir()
        (self.root / "docs/evidence").mkdir(parents=True)
        (self.root / "docs/evidence/checkpoint.json").write_text("{}", encoding="utf-8")
        package = self.root / "tools/verification"
        package.mkdir(parents=True)
        (self.root / "tools/__init__.py").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "progress.py").write_bytes(Path(progress.__file__).read_bytes())
        self.state = self.root / "planning/IMPLEMENTATION_STATE.json"
        self.output = self.root / progress.DEFAULT_OUTPUT_JOURNAL
        self.entry_path = self.root / "docs/evidence/entry.json"
        self.entry_path.write_text(json.dumps(ENTRY), encoding="utf-8")
        self.state.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-B", "-m", "tools.verification.progress",
             *map(str, arguments)],
            cwd=self.root, capture_output=True, text=True, check=False, timeout=10,
        )

    def record_valid_baseline(self):
        completed = self.cli("record", "--entry", self.entry_path)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return self.state.read_bytes(), self.output.read_bytes()

    def assert_sanitized(self, completed, stream, expected):
        combined = completed.stdout + completed.stderr
        self.assertIn(expected, combined)
        self.assertNotIn("Traceback", combined)
        self.assertNotIn(SENTINEL, combined)

    def test_validate_cli_refuses_malformed_canonical_without_mutation_or_leak(self):
        baseline_output = self.record_valid_baseline()[1]
        malformed = (
            (b'{"private_note":"' + SENTINEL.encode() + b'"',
             "Canonical implementation journal is not valid UTF-8 JSON"),
            (b"{\xff", "Canonical implementation journal is not valid UTF-8 JSON"),
            (json.dumps([SENTINEL]).encode(), "Canonical implementation journal must be a JSON object"),
        )
        for payload, expected in malformed:
            with self.subTest(payload=payload[:16]):
                self.state.write_bytes(payload)
                before = self.state.read_bytes(), self.output.read_bytes()
                result = self.cli("validate")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                self.assert_sanitized(result, "stdout", expected)
                self.assertIn("Progress journal validation: FAIL", result.stdout)
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)
                self.assertEqual(self.output.read_bytes(), baseline_output)

    def test_validate_cli_explicit_malformed_state_is_read_only(self):
        self.record_valid_baseline()
        alternate = self.root / "planning/alternate.json"
        alternate.write_bytes(b'{"private_note":"' + SENTINEL.encode() + b'"')
        before = self.state.read_bytes(), self.output.read_bytes(), alternate.read_bytes()
        result = self.cli("validate", "--state", alternate)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assert_sanitized(result, "stdout",
                              "Canonical implementation journal is not valid UTF-8 JSON")
        self.assertIn("Progress journal validation: FAIL", result.stdout)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes(),
                          alternate.read_bytes()), before)

    def test_record_cli_refuses_malformed_canonical_without_mutation_or_leak(self):
        self.record_valid_baseline()
        next_entry = {
            **ENTRY, "milestone_id": "MJ008-READBACK-2",
            "timestamp": "2026-12-27T18:01:00Z",
        }
        self.entry_path.write_text(json.dumps(next_entry), encoding="utf-8")
        malformed = (
            (b'{"private_note":"' + SENTINEL.encode() + b'"',
             "Canonical implementation journal is not valid UTF-8 JSON"),
            (b"{\xff", "Canonical implementation journal is not valid UTF-8 JSON"),
            (json.dumps([SENTINEL]).encode(), "Canonical implementation journal must be a JSON object"),
            (json.dumps({"milestone_journal": "not-a-list"}).encode(),
             "Implementation milestone journal is not a list"),
        )
        for payload, expected in malformed:
            with self.subTest(payload=payload[:16]):
                self.state.write_bytes(payload)
                before = self.state.read_bytes(), self.output.read_bytes()
                result = self.cli("record", "--entry", self.entry_path)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("Progress journal cannot record:", result.stderr)
                self.assert_sanitized(result, "stderr", expected)
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

    def test_record_cli_refuses_malformed_entry_json_without_mutation_or_leak(self):
        before = self.record_valid_baseline()
        malformed = (
            (b'{"private_note":"' + SENTINEL.encode() + b'"',
             "Milestone entry is not valid UTF-8 JSON"),
            (b"{\xff", "Milestone entry is not valid UTF-8 JSON"),
            (json.dumps([SENTINEL]).encode(), "Milestone entry must be a JSON object"),
        )
        for payload, expected in malformed:
            with self.subTest(payload=payload[:16]):
                self.entry_path.write_bytes(payload)
                result = self.cli("record", "--entry", self.entry_path)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("Progress journal cannot record:", result.stderr)
                self.assert_sanitized(result, "stderr", expected)
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

    def test_record_and_resume_cli_preserve_exact_eleven_field_readback(self):
        before_record = self.state.read_bytes()
        self.record_valid_baseline()
        canonical = json.loads(self.state.read_bytes())
        self.assertEqual(canonical["milestone_journal"], [ENTRY])
        self.assertEqual(canonical["current_phase"], ENTRY["current_phase"])
        self.assertEqual(canonical["last_safe_checkpoint"], ENTRY["last_safe_checkpoint"])
        self.assertNotEqual(self.state.read_bytes(), before_record)
        self.assertEqual(
            json.loads(self.output.read_bytes()),
            {**ENTRY, "schema_version": 1},
        )
        before_readback = self.state.read_bytes(), self.output.read_bytes()

        validated = self.cli("validate")
        self.assertEqual(validated.returncode, 0, validated.stdout + validated.stderr)
        self.assertEqual(validated.stdout, "Progress journal validation: PASS\n")
        self.assertEqual(validated.stderr, "")

        canonical_resume = self.cli("resume")
        self.assertEqual(canonical_resume.returncode, 0, canonical_resume.stderr)
        self.assertEqual(canonical_resume.stderr, "")
        canonical_snapshot = json.loads(canonical_resume.stdout)
        for field in progress.AUTHORITATIVE_FIELDS:
            self.assertEqual(canonical_snapshot[field], ENTRY[field])
        self.assertEqual(canonical_snapshot["latest_milestone"], ENTRY)

        output_resume = self.cli("resume", "--source", self.output)
        self.assertEqual(output_resume.returncode, 0, output_resume.stderr)
        self.assertEqual(output_resume.stderr, "")
        output_snapshot = json.loads(output_resume.stdout)
        for field in progress.AUTHORITATIVE_FIELDS:
            self.assertEqual(output_snapshot[field], ENTRY[field])
        self.assertEqual(
            output_snapshot["latest_milestone"],
            {**ENTRY, "schema_version": 1},
        )
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before_readback)


if __name__ == "__main__":
    unittest.main()
