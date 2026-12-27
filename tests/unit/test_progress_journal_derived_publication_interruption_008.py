"""An exit after the derived journal replacement must resume without duplication."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.verification import progress


def _journal_bytes(value):
    """Match write_atomic_json's platform text newline translation."""
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    return text.replace("\n", os.linesep).encode("utf-8")


class ProgressJournalDerivedPublicationInterruptionTests(unittest.TestCase):
    """Synthetic isolated process exit after both journal replacements."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-journal-derived-interruption-008-",
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "planning").mkdir()
        (self.root / "docs/evidence").mkdir(parents=True)
        (self.root / "docs/evidence/checkpoint.json").write_text("{}", encoding="utf-8")
        self.state = self.root / "planning/IMPLEMENTATION_STATE.json"
        self.state.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        self.output = self.root / progress.DEFAULT_OUTPUT_JOURNAL
        package = self.root / "tools/verification"
        package.mkdir(parents=True)
        (self.root / "tools/__init__.py").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "progress.py").write_bytes(Path(progress.__file__).read_bytes())
        self.entry_path = self.root / "docs/evidence/entry.json"
        self.entry = {
            "milestone_id": "CHECKPOINT-1",
            "timestamp": "2026-11-03T00:00:00Z",
            "current_phase": "FIRST",
            "completed_steps": ["Verified owned fixture"],
            "files_added": ["docs/evidence/checkpoint.json"],
            "files_modified": ["planning/IMPLEMENTATION_STATE.json"],
            "tests_completed": ["Owned subprocess checkpoint"],
            "tests_remaining": ["Physical host restart"],
            "migrations_applied": [],
            "live_integrations_tested": [],
            "known_errors": [],
            "known_limitations": ["Synthetic isolated evidence only"],
            "last_safe_checkpoint": {
                "git_commit": "a" * 40,
                "evidence_path": "docs/evidence/checkpoint.json",
            },
        }
        self.record(self.entry)

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-B", "-m", "tools.verification.progress",
             *map(str, arguments)],
            cwd=self.root, capture_output=True, text=True, check=False, timeout=10,
        )

    def record(self, entry):
        self.entry_path.write_text(json.dumps(entry), encoding="utf-8")
        completed = self.cli("record", "--entry", self.entry_path)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_exit_after_derived_replacement_resumes_and_duplicate_retry_is_refused(self):
        first_state_bytes = self.state.read_bytes()
        second = {
            **self.entry, "milestone_id": "CHECKPOINT-2",
            "timestamp": "2026-11-03T00:01:00Z", "current_phase": "SECOND",
            "completed_steps": ["Second checkpoint published before acknowledgement"],
        }
        self.entry_path.write_text(json.dumps(second), encoding="utf-8")
        script = """
import os, sys
from pathlib import Path
from tools.verification import progress
state = Path(sys.argv[1]).resolve()
output = Path(sys.argv[2]).resolve()
replace = progress.os.replace
def exit_after_derived_replace(source, target):
    replace(source, target)
    if Path(target).resolve() == output:
        os._exit(73)
progress.os.replace = exit_after_derived_replace
sys.argv = ["progress", "record", "--entry", sys.argv[3]]
raise SystemExit(progress.main())
"""
        completed = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.state), str(self.output),
             str(self.entry_path)],
            cwd=self.root, capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(completed.returncode, 73, completed.stdout + completed.stderr)
        self.assertEqual(completed.stdout, "")

        expected_state = json.loads(first_state_bytes)
        expected_state["milestone_journal"].append(second)
        expected_state["current_milestone"] = second["milestone_id"]
        expected_state["current_phase"] = second["current_phase"]
        expected_state["last_safe_checkpoint"] = second["last_safe_checkpoint"]
        expected_state_bytes = _journal_bytes(expected_state)
        expected_output = progress.extract_machine_readable_state(second, expected_state)
        expected_output_bytes = _journal_bytes(expected_output)
        crashed_state_bytes = self.state.read_bytes()
        crashed_output_bytes = self.output.read_bytes()
        self.assertEqual(crashed_state_bytes, expected_state_bytes)
        self.assertEqual(crashed_output_bytes, expected_output_bytes)
        self.assertEqual(list(self.state.parent.glob("*.tmp")), [])
        self.assertEqual(list(self.output.parent.glob("*.tmp")), [])

        validated = self.cli("validate")
        self.assertEqual(validated.returncode, 0, validated.stdout + validated.stderr)
        self.assertEqual(validated.stdout, "Progress journal validation: PASS\n")
        self.assertEqual(
            (self.state.read_bytes(), self.output.read_bytes()),
            (crashed_state_bytes, crashed_output_bytes),
        )
        resumed = self.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["latest_milestone"], second)
        self.assertEqual(
            (self.state.read_bytes(), self.output.read_bytes()),
            (crashed_state_bytes, crashed_output_bytes),
        )
        synced = self.cli("sync")
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertEqual(self.state.read_bytes(), crashed_state_bytes)
        self.assertEqual(self.output.read_bytes(), crashed_output_bytes)
        resynced = self.cli("sync")
        self.assertEqual(resynced.returncode, 0, resynced.stderr)
        self.assertEqual(self.state.read_bytes(), crashed_state_bytes)
        self.assertEqual(self.output.read_bytes(), crashed_output_bytes)

        duplicate = self.cli("record", "--entry", self.entry_path)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn("Duplicate milestone", duplicate.stderr)
        self.assertEqual(
            (self.state.read_bytes(), self.output.read_bytes()),
            (crashed_state_bytes, crashed_output_bytes),
        )

        third = {
            **second, "milestone_id": "CHECKPOINT-3",
            "timestamp": "2026-11-03T00:02:00Z", "current_phase": "RESUMED",
        }
        self.record(third)
        journal = json.loads(self.state.read_bytes())
        self.assertEqual(
            [row["milestone_id"] for row in journal["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2", "CHECKPOINT-3"],
        )
        self.assertEqual(
            json.loads(self.output.read_bytes()),
            progress.extract_machine_readable_state(third, journal),
        )
        final_validation = self.cli("validate")
        self.assertEqual(
            final_validation.returncode, 0,
            final_validation.stdout + final_validation.stderr,
        )


if __name__ == "__main__":
    unittest.main()
