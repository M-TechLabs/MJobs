"""Owned process interruptions during isolated progress-journal publication."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from uuid import uuid4

from tests.unit import test_progress_journal_recovery as recovery
from tools.verification import progress


CHILD_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path
from tools.verification import progress

state = Path(sys.argv[1]).resolve()
entry_path = Path(sys.argv[2]).resolve()
ready = Path(sys.argv[3]).resolve()
token = sys.argv[4]
scenario = sys.argv[5]
real_replace = os.replace
real_fsync = os.fsync
ready_tmp = ready.with_name(ready.name + ".tmp")

def signal_ready(phase, target=None):
    payload = json.dumps({
        "pid": os.getpid(),
        "owner_pid": os.getppid(),
        "token": token,
        "phase": phase,
        "state": str(state),
        "target": str(target) if target is not None else None,
    }).encode("utf-8")
    with ready_tmp.open("wb") as marker:
        marker.write(payload)
        marker.flush()
        real_fsync(marker.fileno())
    real_replace(ready_tmp, ready)

def hold_until_interrupted():
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        time.sleep(0.02)
    raise TimeoutError("Parent did not interrupt the owned fixture child")

if scenario == "canonical-staging":
    real_dump = progress.json.dump
    def partial_dump(data, handle, **kwargs):
        if Path(handle.name).parent.resolve() == state.parent:
            payload = json.dumps(data, **kwargs)
            split = max(1, len(payload) // 2)
            handle.write(payload[:split])
            handle.flush()
            signal_ready("canonical-staging", Path(handle.name))
            hold_until_interrupted()
        return real_dump(data, handle, **kwargs)
    progress.json.dump = partial_dump
elif scenario == "derived-staging":
    def interrupt_derived_replace(source, target):
        if Path(target).resolve() != state and Path(source).suffix == ".tmp":
            signal_ready("derived-staging", Path(source))
            hold_until_interrupted()
        return real_replace(source, target)
    progress.os.replace = interrupt_derived_replace
elif scenario == "after-derived-publication":
    real_write = progress.write_atomic_json
    def observe_write(target_path, data):
        real_write(target_path, data)
        if Path(target_path).resolve() != state:
            signal_ready("after-derived-publication", Path(target_path))
            hold_until_interrupted()
    progress.write_atomic_json = observe_write
else:
    raise AssertionError(f"unknown scenario: {scenario}")

sys.argv = ["progress", "record", "--entry", str(entry_path)]
raise SystemExit(progress.main())
"""


class ProgressJournalInterruption008Tests(unittest.TestCase):
    def setUp(self):
        self.fixture = recovery.ProgressJournalRecoveryTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root
        self.state = self.fixture.state
        self.output = self.fixture.output
        self.entry = self.fixture.entry

    def milestone(self, identifier, timestamp, phase, commit_digit):
        return {
            **self.entry,
            "milestone_id": identifier,
            "timestamp": timestamp,
            "current_phase": phase,
            "completed_steps": [f"Completed {identifier}"],
            "files_added": [f"docs/evidence/{identifier}.json"],
            "files_modified": [f"planning/{identifier}.json"],
            "tests_completed": [f"test-{identifier}"],
            "tests_remaining": ["Physical host restart and power-loss durability"],
            "migrations_applied": [f"migration-{identifier}"],
            "live_integrations_tested": [f"integration-{identifier}"],
            "known_errors": [f"error-{identifier}"],
            "known_limitations": [f"limitation-{identifier}"],
            "last_safe_checkpoint": {
                "git_commit": commit_digit * 40,
                "evidence_path": "docs/evidence/checkpoint.json",
            },
        }

    def start_child(self, scenario, entry):
        entry_path = self.root / "docs/evidence/entry.json"
        entry_path.write_text(json.dumps(entry), encoding="utf-8")
        ready = self.root / f"{scenario}.ready.json"
        token = uuid4().hex
        interpreter = sys.executable
        if os.name == "nt":
            interpreter = getattr(sys, "_base_executable", None) or interpreter
        command = [interpreter, "-B", "-c", CHILD_SCRIPT, str(self.state),
                   str(entry_path), str(ready), token, scenario]
        child = subprocess.Popen(
            command, cwd=self.root, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)
        self.addCleanup(cleanup)

        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            if child.poll() is not None:
                out, err = child.communicate(timeout=2)
                self.fail(f"Owned child exited before {scenario} barrier: {out} {err}")
            time.sleep(0.02)
        self.assertTrue(ready.exists(), f"Owned child did not reach {scenario} barrier")
        payload = json.loads(ready.read_text(encoding="utf-8"))
        self.assertEqual(payload["pid"], child.pid)
        self.assertEqual(payload["owner_pid"], os.getpid())
        self.assertEqual(payload["token"], token)
        self.assertEqual(payload["phase"], scenario)
        self.assertEqual(payload["state"], str(self.state.resolve()))
        self.assertEqual(child.args, command)
        self.assertIsNone(child.poll(), "Owned child must remain paused at barrier")
        if os.name == "nt":
            get_process_id = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessId
            get_process_id.argtypes = [ctypes.c_void_p]
            get_process_id.restype = ctypes.c_ulong
            self.assertEqual(get_process_id(ctypes.c_void_p(child._handle)), child.pid)
        return child, payload

    def stop_child(self, child):
        self.assertIsNone(child.poll(), "Owned child must still be paused at barrier")
        # Only the exact Popen-owned child handle is interrupted; no name-based
        # or process-tree termination is used.
        child.kill()
        out, err = child.communicate(timeout=10)
        self.assertIsNotNone(child.poll())
        self.assertNotEqual(child.returncode, 0, f"Child was not interrupted: {out} {err}")

    def assert_resumed_entry(self, snapshot, entry):
        for field in progress.AUTHORITATIVE_FIELDS:
            self.assertEqual(snapshot[field], entry[field])
        self.assertEqual(snapshot["latest_milestone"], entry)

    def test_kill_during_canonical_staging_preserves_prior_checkpoint_and_retries_once(self):
        next_entry = self.milestone(
            "CHECKPOINT-2", "2026-11-03T00:01:00Z", "SECOND", "2",
        )
        before = self.state.read_bytes(), self.output.read_bytes()
        child, payload = self.start_child("canonical-staging", next_entry)
        staging = Path(payload["target"]).resolve()
        self.assertEqual(staging.parent, self.state.parent)
        self.assertRegex(staging.name, r"^\.IMPLEMENTATION_STATE-.*\.tmp$")
        partial = staging.read_bytes()
        self.assertTrue(partial)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(partial.decode("utf-8"))
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)
        self.stop_child(child)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)
        self.assertEqual(staging.read_bytes(), partial)

        validated = self.fixture.cli("validate")
        self.assertEqual(validated.returncode, 0, validated.stdout + validated.stderr)
        resumed = self.fixture.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assert_resumed_entry(json.loads(resumed.stdout), self.entry)
        self.assertEqual((self.state.read_bytes(), self.output.read_bytes()), before)

        self.fixture.record(next_entry)
        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(
            [row["milestone_id"] for row in canonical["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2"],
        )
        self.fixture.assert_current_output()

    def test_kill_during_derived_staging_recovers_canonical_once(self):
        next_entry = self.milestone(
            "CHECKPOINT-2", "2026-11-03T00:01:00Z", "SECOND", "2",
        )
        before = self.state.read_bytes(), self.output.read_bytes()
        child, payload = self.start_child("derived-staging", next_entry)
        staging = Path(payload["target"]).resolve()
        self.assertEqual(staging.parent, self.output.parent)
        self.assertNotEqual(staging, self.output)
        self.assertEqual(staging.suffix, ".tmp")
        self.assertEqual(
            json.loads(staging.read_text(encoding="utf-8"))["milestone_id"],
            "CHECKPOINT-2",
        )
        self.stop_child(child)

        canonical_bytes = self.state.read_bytes()
        self.assertNotEqual(canonical_bytes, before[0])
        self.assertEqual(
            json.loads(canonical_bytes)["milestone_journal"],
            [self.entry, next_entry],
        )
        self.assertEqual(self.output.read_bytes(), before[1])

        invalid = self.fixture.cli("validate")
        self.assertEqual(invalid.returncode, 1, invalid.stdout + invalid.stderr)
        self.assertIn("disagrees with latest milestone", invalid.stdout)
        refused = self.fixture.cli("resume")
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertEqual(refused.stdout, "")
        self.assertIn("derived output is stale or corrupt", refused.stderr)
        self.assertIn("tools.verification.progress sync", refused.stderr)
        self.assertEqual(
            (self.state.read_bytes(), self.output.read_bytes()),
            (canonical_bytes, before[1]),
        )

        repaired = self.fixture.cli("sync")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(self.state.read_bytes(), canonical_bytes)
        self.fixture.assert_current_output()
        resumed = self.fixture.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assert_resumed_entry(json.loads(resumed.stdout), next_entry)

        final_entry = self.milestone(
            "CHECKPOINT-3", "2026-11-03T00:02:00Z", "RESUMED", "3",
        )
        self.fixture.record(final_entry)
        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(
            [row["milestone_id"] for row in canonical["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2", "CHECKPOINT-3"],
        )
        self.fixture.assert_current_output()

    def test_kill_after_derived_publication_resumes_exactly_once(self):
        next_entry = self.milestone(
            "CHECKPOINT-2", "2026-11-03T00:01:00Z", "SECOND", "2",
        )
        child, payload = self.start_child("after-derived-publication", next_entry)
        self.assertEqual(Path(payload["target"]).resolve(), self.output.resolve())
        self.stop_child(child)

        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(
            [row["milestone_id"] for row in canonical["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2"],
        )
        self.fixture.assert_current_output()
        before_readback = self.state.read_bytes(), self.output.read_bytes()

        validated = self.fixture.cli("validate")
        self.assertEqual(validated.returncode, 0, validated.stdout + validated.stderr)
        self.assertEqual(validated.stdout, "Progress journal validation: PASS\n")
        resumed = self.fixture.cli("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assert_resumed_entry(json.loads(resumed.stdout), next_entry)
        self.assertEqual(
            (self.state.read_bytes(), self.output.read_bytes()),
            before_readback,
        )

        entry_path = self.root / "docs/evidence/entry.json"
        duplicate = self.fixture.cli("record", "--entry", entry_path)
        self.assertEqual(duplicate.returncode, 2, duplicate.stdout + duplicate.stderr)
        self.assertEqual(duplicate.stdout, "")
        self.assertIn("Duplicate milestone: CHECKPOINT-2", duplicate.stderr)
        self.assertEqual(
            (self.state.read_bytes(), self.output.read_bytes()),
            before_readback,
        )

        final_entry = self.milestone(
            "CHECKPOINT-3", "2026-11-03T00:02:00Z", "RESUMED", "3",
        )
        self.fixture.record(final_entry)
        canonical = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(
            [row["milestone_id"] for row in canonical["milestone_journal"]],
            ["CHECKPOINT-1", "CHECKPOINT-2", "CHECKPOINT-3"],
        )
        self.fixture.assert_current_output()


if __name__ == "__main__":
    unittest.main()
