"""Recover checkpoints after interruptions around canonical publication."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.verification import progress


class ProgressJournalRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-journal-recovery-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "planning").mkdir()
        (self.root / "docs/evidence").mkdir(parents=True)
        self.evidence = self.root / "docs/evidence/checkpoint.json"
        self.evidence.write_text("{}", encoding="utf-8")
        self.state = self.root / "planning/IMPLEMENTATION_STATE.json"
        self.state.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        self.output = self.root / progress.DEFAULT_OUTPUT_JOURNAL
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
        package = self.root / "tools/verification"
        package.mkdir(parents=True)
        (self.root / "tools/__init__.py").write_text("", encoding="utf-8")
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "progress.py").write_bytes(Path(progress.__file__).read_bytes())
        self.record(self.entry)

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-B", "-m", "tools.verification.progress",
             *map(str, arguments)],
            cwd=self.root, capture_output=True, text=True, check=False, timeout=10,
        )

    def record(self, entry):
        path = self.root / "docs/evidence/entry.json"
        path.write_text(json.dumps(entry), encoding="utf-8")
        completed = self.cli("record", "--entry", path)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def interrupt_at_canonical_replace(self, next_entry, *, replace_first):
        script = """
import json, os, sys
from pathlib import Path
from tools.verification import progress
state = Path(sys.argv[1])
replace_first = json.loads(sys.argv[3])
replace = progress.os.replace
fsync = progress.os.fsync
flushed = None

def observe_fsync(descriptor):
    global flushed
    fsync(descriptor)
    flushed = os.fstat(descriptor)

def interrupt_replace(source, target):
    if Path(target) != state:
        return replace(source, target)
    if flushed is None or not os.path.samestat(os.stat(source), flushed):
        raise AssertionError("Canonical staging file was not fsynced before replacement")
    if replace_first:
        replace(source, target)
    os._exit(73)

progress.os.fsync = observe_fsync
progress.os.replace = interrupt_replace
progress.append_milestone(state, json.loads(sys.argv[2]))
"""
        completed = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.state), json.dumps(next_entry),
             json.dumps(replace_first)],
            cwd=self.root, capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(completed.returncode, 73, completed.stderr)

    def interrupt_after_canonical_replace(self):
        next_entry = {
            **self.entry, "milestone_id": "CHECKPOINT-2",
            "timestamp": "2026-11-03T00:01:00Z", "current_phase": "SECOND",
            "completed_steps": ["New checkpoint committed before output publication"],
        }
        self.interrupt_at_canonical_replace(next_entry, replace_first=True)
        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(canonical["milestone_journal"], [self.entry, next_entry])
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8"))["milestone_id"],
                         "CHECKPOINT-1")
        return next_entry

    def assert_current_output(self):
        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(
            json.loads(self.output.read_text(encoding="utf-8")),
            progress.extract_machine_readable_state(canonical["milestone_journal"][-1],
                                                    canonical),
        )
        self.assertEqual(progress.validate_journal(self.root), [])

    def test_parent_terminates_owned_record_child_at_canonical_replace_barrier(self):
        next_entry = {
            **self.entry, "milestone_id": "CHECKPOINT-2",
            "timestamp": "2026-11-03T00:01:00Z", "current_phase": "SECOND",
            "completed_steps": ["New checkpoint committed before output publication"],
        }
        entry_path = self.root / "docs/evidence/entry.json"
        entry_path.write_text(json.dumps(next_entry), encoding="utf-8")
        barrier = self.root / "record-child-at-canonical-replace.json"
        marker_temp = barrier.with_name(barrier.name + ".tmp")
        temp_ready = barrier.with_name(barrier.name + ".ready")
        release_marker = barrier.with_name(barrier.name + ".release")
        token = uuid4().hex
        script = r"""
import json, os, sys, time
from pathlib import Path
from tools.verification import progress
state = Path(sys.argv[1]).resolve()
barrier = Path(sys.argv[3]).resolve()
token = sys.argv[4]
marker_temp = barrier.with_name(barrier.name + ".tmp")
temp_ready = barrier.with_name(barrier.name + ".ready")
release_marker = barrier.with_name(barrier.name + ".release")
replace = progress.os.replace
def replace_then_wait(source, target):
    replace(source, target)
    if Path(target).resolve() == state:
        payload = json.dumps({
            "pid": os.getpid(), "owner_pid": os.getppid(), "token": token,
            "state": str(state), "phase": "after-canonical-replace",
        }).encode("utf-8")
        split = len(payload) // 2
        with marker_temp.open("wb") as marker:
            marker.write(payload[:split])
            marker.flush()
            temp_ready.touch()
            expires = time.monotonic() + 30
            while not release_marker.exists():
                if time.monotonic() >= expires:
                    raise TimeoutError("Parent did not release the fixture marker")
                time.sleep(0.02)
            marker.write(payload[split:])
            marker.flush()
        replace(marker_temp, barrier)
        time.sleep(30)
        raise TimeoutError("Parent did not interrupt the test child")
progress.os.replace = replace_then_wait
sys.argv = ["progress", "record", "--entry", sys.argv[2]]
raise SystemExit(progress.main())
"""
        # The Windows venv launcher starts another process. Popen must own
        # the interpreter that actually publishes the synthetic checkpoint.
        interpreter = sys.executable
        if os.name == "nt":
            interpreter = getattr(sys, "_base_executable", None) or interpreter
        command = [interpreter, "-B", "-c", script, str(self.state),
                   str(entry_path), str(barrier), token]
        child = subprocess.Popen(
            command, cwd=self.root, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertNotEqual(child.pid, os.getpid())
            deadline = time.monotonic() + 10
            while not temp_ready.exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    stdout, stderr = child.communicate(timeout=2)
                    self.fail(f"owned record child exited before marker staging: {stdout} {stderr}")
                time.sleep(0.02)
            self.assertTrue(temp_ready.exists(), "record child did not stage marker temp")
            partial = marker_temp.read_bytes()
            expected_marker = json.dumps({
                "pid": child.pid, "owner_pid": os.getpid(), "token": token,
                "state": str(self.state.resolve()), "phase": "after-canonical-replace",
            }).encode("utf-8")
            self.assertGreater(len(partial), 0)
            self.assertLess(len(partial), len(expected_marker))
            self.assertEqual(partial, expected_marker[:len(partial)])
            self.assertFalse(barrier.exists(), "fixture must not see the open partial marker")
            self.assertIsNone(child.poll(), "owned child must remain blocked before marker publish")
            release_marker.touch()
            deadline = time.monotonic() + 10
            while not barrier.exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    stdout, stderr = child.communicate(timeout=2)
                    self.fail(f"owned record child exited before published barrier: {stdout} {stderr}")
                time.sleep(0.02)
            self.assertTrue(barrier.exists(), "record child did not reach replace barrier")
            self.assertEqual(barrier.read_bytes(), expected_marker)
            reached = json.loads(barrier.read_text(encoding="utf-8"))
            self.assertEqual(reached["phase"], "after-canonical-replace")
            self.assertEqual(reached["pid"], child.pid)
            self.assertEqual(reached["owner_pid"], os.getpid())
            self.assertEqual(reached["token"], token)
            self.assertEqual(reached["state"], str(self.state.resolve()))
            self.assertFalse(marker_temp.exists(), "atomic replace must consume the sibling temp")
            self.assertEqual(child.args, command)
            self.assertIsNone(child.poll(), "owned child must still be blocked at barrier")
            if os.name == "nt":
                get_process_id = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessId
                get_process_id.argtypes = [ctypes.c_void_p]
                get_process_id.restype = ctypes.c_ulong
                self.assertEqual(get_process_id(ctypes.c_void_p(child._handle)), child.pid)

            # Terminate only the Popen-owned child handle; no name-based or tree kill.
            child.terminate()
            stdout, stderr = child.communicate(timeout=10)
            self.assertNotEqual(child.returncode, 0, f"child was not terminated: {stdout} {stderr}")
            self.assertIsNotNone(child.poll())
        finally:
            if child.poll() is None:
                child.terminate()
                child.communicate(timeout=10)

        canonical_before = self.state.read_bytes()
        output_before = self.output.read_bytes()
        canonical = json.loads(canonical_before)
        self.assertEqual(canonical["milestone_journal"], [self.entry, next_entry])
        self.assertEqual(json.loads(output_before)["milestone_id"], "CHECKPOINT-1")

        refused_resume = self.cli("resume")
        self.assertNotEqual(refused_resume.returncode, 0)
        self.assertEqual(refused_resume.stdout, "")
        self.assertEqual(
            refused_resume.stderr,
            "Progress journal cannot resume: Canonical implementation journal is valid, "
            "but its derived output is stale or corrupt; run `python -m "
            "tools.verification.progress sync` to repair it\n",
        )
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()),
                         (canonical_before, output_before))

        repaired = self.cli("sync")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(self.state.read_bytes(), canonical_before)
        self.assert_current_output()
        resumed = self.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["latest_milestone"], next_entry)

        final_entry = {
            **next_entry, "milestone_id": "CHECKPOINT-3",
            "timestamp": "2026-11-03T00:02:00Z", "current_phase": "RESUMED",
        }
        self.record(final_entry)
        self.assertEqual(
            [row["milestone_id"] for row in
             json.loads(self.state.read_text(encoding="utf-8"))["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2", "CHECKPOINT-3"],
        )
        self.assert_current_output()

    def test_interrupted_staging_resumes_prior_checkpoint_and_retries_once(self):
        next_entry = {
            **self.entry, "milestone_id": "CHECKPOINT-2",
            "timestamp": "2026-11-03T00:01:00Z", "current_phase": "SECOND",
        }
        before = self.state.read_bytes(), self.output.read_bytes()
        self.interrupt_at_canonical_replace(next_entry, replace_first=False)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

        # Leave any staging file from the abrupt exit in place during recovery.
        resumed = self.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["latest_milestone"], self.entry)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

        self.record(next_entry)
        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(canonical["milestone_journal"], [self.entry, next_entry])
        self.assert_current_output()

    def test_interrupted_append_is_repaired_by_fresh_sync_then_resumed_without_duplicate(self):
        next_entry = self.interrupt_after_canonical_replace()
        before = self.state.read_bytes(), self.output.read_bytes()
        invalid = self.cli("validate")
        self.assertEqual(invalid.returncode, 1, invalid.stderr)
        self.assertIn("disagrees with latest milestone", invalid.stdout)
        refused_resume = self.cli("resume")
        self.assertNotEqual(refused_resume.returncode, 0)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

        repaired = self.cli("sync")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(self.state.read_bytes(), before[0])
        self.assert_current_output()
        resumed = self.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["latest_milestone"], next_entry)

        final_entry = {
            **next_entry, "milestone_id": "CHECKPOINT-3",
            "timestamp": "2026-11-03T00:02:00Z", "current_phase": "RESUMED",
        }
        self.record(final_entry)
        self.assertEqual(
            [row["milestone_id"] for row in
             json.loads(self.state.read_text(encoding="utf-8"))["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2", "CHECKPOINT-3"],
        )
        self.assert_current_output()

    def test_validation_checks_every_authoritative_field_and_checkpoint_identity(self):
        original = json.loads(self.output.read_text(encoding="utf-8"))
        for field in (*progress.AUTHORITATIVE_FIELDS, "milestone_id", "timestamp",
                      "schema_version"):
            with self.subTest(field=field):
                changed = dict(original)
                if field in progress.LIST_FIELDS:
                    changed[field] = [*original[field], "STALE_OUTPUT_SENTINEL"]
                elif field == "last_safe_checkpoint":
                    changed[field] = {**original[field], "git_commit": "b" * 40}
                elif field == "schema_version":
                    changed[field] = 2
                elif field == "timestamp":
                    changed[field] = "2026-11-03T00:00:01Z"
                else:
                    changed[field] = "STALE_OUTPUT_SENTINEL"
                self.output.write_text(json.dumps(changed), encoding="utf-8")
                before = self.state.read_bytes(), self.output.read_bytes()
                self.assertIn(f"Outputs journal {field} disagrees with latest milestone",
                              progress.validate_journal(self.root))
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

    def test_sync_replaces_corrupt_derived_json_without_changing_canonical_bytes(self):
        self.output.write_text("{truncated", encoding="utf-8")
        before = self.state.read_bytes()
        self.assertTrue(progress.validate_journal(self.root))
        repaired = self.cli("sync")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(self.state.read_bytes(), before)
        self.assert_current_output()

    def test_sync_repairs_missing_derived_evidence_without_rewriting_canonical(self):
        payload = json.loads(self.output.read_text(encoding="utf-8"))
        payload["last_safe_checkpoint"]["evidence_path"] = "docs/evidence/missing-checkpoint.json"
        self.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                               encoding="utf-8")
        before = self.state.read_bytes()

        errors = progress.validate_journal(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("Outputs journal evidence is missing or outside repository", errors[0])
        repaired = self.cli("sync")

        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(self.state.read_bytes(), before)
        self.assert_current_output()
        repaired_output = self.output.read_bytes()
        self.assertNotIn(b"missing-checkpoint.json", repaired_output)

        repeated_sync = self.cli("sync")
        self.assertEqual(repeated_sync.returncode, 0, repeated_sync.stderr)
        self.assertEqual(self.output.read_bytes(), repaired_output)

    def test_sync_refuses_invalid_canonical_even_with_valid_derived_output(self):
        canonical = self.state.read_bytes()
        for defect in ("invalid_json", "missing_evidence", "phase_mismatch"):
            with self.subTest(defect=defect):
                self.state.write_bytes(canonical)
                self.evidence.write_text("{}", encoding="utf-8")
                if defect == "invalid_json":
                    self.state.write_text("{truncated", encoding="utf-8")
                elif defect == "missing_evidence":
                    self.evidence.unlink()
                else:
                    changed = json.loads(canonical)
                    changed["current_phase"] = "NOT_THE_COMMITTED_PHASE"
                    self.state.write_text(json.dumps(changed), encoding="utf-8")
                before = self.state.read_bytes(), self.output.read_bytes()
                refused = self.cli("sync")
                self.assertNotEqual(refused.returncode, 0)
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

    def test_sync_and_resume_refuse_malformed_canonical_without_fallback_or_leak(self):
        derived = self.output.read_bytes()
        malformed_states = (
            b'{"private_note":"SENSITIVE_JOURNAL_SENTINEL"',
            b'{\xff',
            b'["SENSITIVE_JOURNAL_SENTINEL"]',
        )

        for canonical in malformed_states:
            for command in ("sync", "resume"):
                with self.subTest(canonical=canonical, command=command):
                    self.state.write_bytes(canonical)
                    completed = self.cli(command)
                    self.assertNotEqual(completed.returncode, 0)
                    self.assertIn("Progress journal cannot", completed.stderr)
                    for stream in (completed.stdout, completed.stderr):
                        self.assertNotIn("Traceback", stream)
                        self.assertNotIn("SENSITIVE_JOURNAL_SENTINEL", stream)
                    self.assertEqual(completed.stdout, "")
                    self.assertEqual(self.state.read_bytes(), canonical)
                    self.assertEqual(self.output.read_bytes(), derived)

    def test_sync_and_resume_refuse_invalid_checkpoint_without_leaking_path(self):
        canonical_state = json.loads(self.state.read_text(encoding="utf-8"))
        marker = "SENSITIVE_PRIVATE_EVIDENCE_PATH_SENTINEL"
        canonical_state["last_safe_checkpoint"]["evidence_path"] = marker
        canonical_state["milestone_journal"][-1]["last_safe_checkpoint"]["evidence_path"] = marker
        canonical = json.dumps(canonical_state).encode("utf-8")
        derived = self.output.read_bytes()
        self.state.write_bytes(canonical)

        for command in ("sync", "resume"):
            with self.subTest(command=command):
                completed = self.cli(command)
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, "")
                self.assertIn("Checkpoint evidence is missing", completed.stderr)
                self.assertIn("restore a valid checkpoint", completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
                self.assertNotIn(marker, completed.stdout + completed.stderr)
                self.assertEqual(self.state.read_bytes(), canonical)
                self.assertEqual(self.output.read_bytes(), derived)

    def test_resume_refuses_private_evidence_path_from_explicit_or_fallback_output(self):
        marker = "SENSITIVE_OUTPUT_EVIDENCE_PATH_SENTINEL"
        payload = json.loads(self.output.read_text(encoding="utf-8"))
        payload["last_safe_checkpoint"]["evidence_path"] = marker
        invalid_output = json.dumps(payload).encode("utf-8")
        self.output.write_bytes(invalid_output)

        explicit = self.cli("resume", "--source", self.output)
        self.assertNotEqual(explicit.returncode, 0)
        self.assertEqual(explicit.stdout, "")
        self.assertIn("Checkpoint evidence is missing", explicit.stderr)
        self.assertIn("repair the selected outputs journal", explicit.stderr)
        self.assertNotIn(marker, explicit.stdout + explicit.stderr)
        self.assertNotIn("Traceback", explicit.stderr)
        self.assertEqual(self.output.read_bytes(), invalid_output)

        self.state.unlink()
        fallback = self.cli("resume")
        self.assertNotEqual(fallback.returncode, 0)
        self.assertEqual(fallback.stdout, "")
        self.assertIn("Checkpoint evidence is missing", fallback.stderr)
        self.assertIn("repair the selected outputs journal", fallback.stderr)
        self.assertNotIn(marker, fallback.stdout + fallback.stderr)
        self.assertNotIn("Traceback", fallback.stderr)
        self.assertEqual(self.output.read_bytes(), invalid_output)
        self.assertFalse(self.state.exists())

    def test_sync_and_resume_refuse_empty_canonical_milestone_list_cleanly(self):
        canonical = json.dumps({"schema_version": 1, "milestone_journal": []}).encode("utf-8")
        derived = self.output.read_bytes()
        self.state.write_bytes(canonical)
        for command in ("sync", "resume"):
            with self.subTest(command=command):
                refused = self.cli(command)
                self.assertNotEqual(refused.returncode, 0)
                self.assertEqual(refused.stdout, "")
                self.assertIn("Implementation milestone journal is empty or missing", refused.stderr)
                self.assertNotIn("Traceback", refused.stderr)
                self.assertEqual(self.state.read_bytes(), canonical)
                self.assertEqual(self.output.read_bytes(), derived)

    def test_failed_output_replacement_preserves_files_and_allows_explicit_retry(self):
        self.interrupt_after_canonical_replace()
        before = self.state.read_bytes(), self.output.read_bytes()
        with patch.object(progress.os, "replace", side_effect=OSError("owned sync interruption")):
            with self.assertRaises(OSError):
                progress.sync_implementation_state(self.root)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)
        self.assertEqual(list(self.output.parent.glob("*.tmp")), [])
        progress.sync_implementation_state(self.root)
        self.assertEqual(self.state.read_bytes(), before[0])
        self.assert_current_output()

    def test_sync_cannot_publish_a_derived_copy_over_canonical_history(self):
        before = self.state.read_bytes(), self.output.read_bytes()
        destinations = (self.state, self.state.parent / ".." / "planning" / self.state.name)
        for destination in destinations:
            with self.subTest(destination=str(destination.relative_to(self.root))):
                self.state.write_bytes(before[0])
                self.output.write_bytes(before[1])
                refused = self.cli("sync", "--output", destination)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Output journal must be separate from canonical state", refused.stderr)
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

    def test_record_refuses_canonical_output_before_appending_a_milestone(self):
        entry = {
            **self.entry, "milestone_id": "CHECKPOINT-2",
            "timestamp": "2026-11-03T00:01:00Z", "current_phase": "SECOND",
        }
        entry_path = self.root / "docs/evidence/entry.json"
        entry_path.write_text(json.dumps(entry), encoding="utf-8")
        before = self.state.read_bytes(), self.output.read_bytes()
        destinations = (self.state, self.state.parent / ".." / "planning" / self.state.name)
        for destination in destinations:
            with self.subTest(destination=str(destination.relative_to(self.root))):
                self.state.write_bytes(before[0])
                self.output.write_bytes(before[1])
                refused = self.cli("record", "--entry", entry_path,
                                   "--output-path", destination)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("Output journal must be separate from canonical state", refused.stderr)
                self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

    def test_custom_sync_destination_does_not_silently_repair_default_output(self):
        self.interrupt_after_canonical_replace()
        before = self.state.read_bytes(), self.output.read_bytes()
        custom = self.root / "outputs/custom-recovery.json"
        repaired = self.cli("sync", "--output", custom)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)
        expected = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(
            json.loads(custom.read_text(encoding="utf-8")),
            progress.extract_machine_readable_state(expected["milestone_journal"][-1],
                                                    expected),
        )
        self.assertTrue(progress.validate_journal(self.root))


if __name__ == "__main__":
    unittest.main()
